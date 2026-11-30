import { $ } from '../core/dom.js';

import { esc, api, toast, fmtMoney, fmtDateTime, dateOnly } from '../core/api.js';

import { pageSlice, renderPager, ensurePagerHost, pagerState } from '../core/pager.js';

import { listSkeletonHtml } from '../core/skeleton.js';

import { uiConfirm, uiForm } from '../core/dialog.js';

import { registerPanel } from './registry.js';

import { B } from '../app/bridge.js';

import { state } from '../core/state.js';
import { refreshIfChanged, invalidateListCache } from '../core/list-cache.js';

import {
  availableComposeChannels as composeChannels,
  channelLabel,
  contactChannels,
  preferredColdChannel,
  phoneDigits,
  instagramHandle,
  getIgOutreachQuota,
  igSoftSendBlockReason,
  refreshIgOutreachQuota,
} from '../features/compose.js';
import {
  cannotContactVia,
  cannotViaLabel,
  clearCannotContact,
  isCannotContact,
  markCannotContact,
} from '../features/cannot-contact.js';
import {
  alreadyConnectedPrimaryId,
  bulkMarkForContact,
  clearAlreadyConnected,
  fetchSameContactSiblings,
  isAlreadyConnected,
  isEngaged,
  isNotEngaged,
  markAlreadyConnected,
  markEngaged,
  markLost,
  setIgAwaitingFollowBack,
} from '../features/already-connected.js';
import { leadHasBooking as sharedLeadHasBooking } from '../features/lead-workflow.js';
import {
  applyDiscoveredIg,
  discoverInstagram,
  leadNeedsIgDiscover,
} from '../features/instagram-discover.js';
import { isFreshDiscoverLead } from './discover.js';

let contactQueueModes = [];
let contactQueuePick = new Set();
let contactQueueQuery = '';
let contactQueueChannel = '';
/** Contacted-tab only (waiting): '' | today | sent */
let contactQueueFollowFilter = '';
/** Contacted-tab: Set of whatsapp|instagram|email — OR filter on *_sent */
let contactQueueSentChannels = new Set();
let contactQueueLocations = {};
let igDiscoverStarted = new Set();
/** Pending country/city from Markets glance until loadContactQueue reads it. */
let pendingCqGeo = null;
/** Bump on each load so older in-flight requests cannot clobber a newer geo nav. */
let cqLoadGen = 0;

/** Apply geo filter for Contact queue navigation (Markets glance / deep-link). */
export function setContactQueueGeoFilter(country, city) {
  pendingCqGeo = {
    country: String(country || '').trim(),
    city: String(city || '').trim(),
  };
  // Do not write <select> here — that can race change-handlers / empty option lists.
}

/** Ensure deep-link country/city exist in the filter option map. */
function seedContactQueueLocations(locations, country, city, leads) {
  const out = {};
  Object.entries(locations || {}).forEach(([c, cities]) => {
    out[c] = [...(cities || [])];
  });
  (leads || []).forEach((b) => {
    const c = String((b && b.country) || '').trim();
    if (!c) return;
    const y = String((b && b.city) || '').trim();
    if (!out[c]) out[c] = [];
    if (y && !out[c].includes(y)) out[c].push(y);
  });
  const ctry = String(country || '').trim();
  const cty = String(city || '').trim();
  if (ctry) {
    if (!out[ctry]) out[ctry] = [];
    if (cty && !out[ctry].includes(cty)) out[ctry].push(cty);
  }
  return out;
}

/**
 * Markets / deep-link: set tab + geo, then fetch that scope directly (bypass list-cache).
 * Avoids stale in-flight CQ loads wiping country/city selects.
 */
export async function navigateContactQueue(opts = {}) {
  if (opts.tab) setContactQueueTab(opts.tab);
  const country = String(opts.country ?? '').trim();
  const city = String(opts.city ?? '').trim();
  pendingCqGeo = { country, city };
  const myGen = ++cqLoadGen;
  const mode = ($('contactQueueMode') && $('contactQueueMode').value) || '';
  const list = $('contactQueueList');
  const pagerHost = list && ensurePagerHost(list, 'contactQueuePager');
  if (list) {
    list.innerHTML = listSkeletonHtml({ rows: 5, label: 'Loading contact queue…' });
    if (pagerHost) pagerHost.innerHTML = '';
  }
  const qs = new URLSearchParams({ product_line: 'STANDALONE', limit: '0' });
  if (mode) qs.set('mode', mode);
  if (country) qs.set('country', country);
  if (city) qs.set('city', city);
  const data = await api('/api/sales/contact-queue?' + qs.toString());
  await refreshIgOutreachQuota().catch(() => {});
  if (myGen !== cqLoadGen) return;
  pendingCqGeo = null;
  const seeded = {
    ...(data || {}),
    locations: seedContactQueueLocations((data && data.locations) || {}, country, city, (data && data.leads) || []),
  };
  // Drop any cached unscoped/scoped entry so the next Refresh matches this nav.
  invalidateListCache('all');
  applyContactQueuePayload(seeded, country, city);
}

function cqLocalDay(){
  const d=new Date();
  const y=d.getFullYear();
  const m=String(d.getMonth()+1).padStart(2,'0');
  const day=String(d.getDate()).padStart(2,'0');
  return `${y}-${m}-${day}`;
}

/** Days since last contact (0 = today). -1 if unknown. */
function daysSinceLastContact(b){
  const last=dateOnly(b&&b.last_contacted_at);
  if(!last) return -1;
  const a=new Date(last+'T12:00:00');
  const bDay=new Date(cqLocalDay()+'T12:00:00');
  return Math.floor((bDay-a)/(24*60*60*1000));
}

/**
 * Exclusive Contacted timing bucket (every contacted lead lands in exactly one):
 * today / sent (waiting on Contacted) → plus3 / plus7 only after due date passes.
 * +7 requires kind graduated by follow-up confirm-sent (never calendar-only).
 */
export function contactQueueFollowBucket(b){
  const today=cqLocalDay();
  const last=dateOnly(b&&b.last_contacted_at);
  const due=dateOnly(b&&b.next_follow_up_at);
  const kind=String((b&&b.follow_up_kind)||'').trim().toLowerCase();
  const since=daysSinceLastContact(b);
  const duePassed=!!due && due<=today;
  const isPlus7Kind=kind==='plus7'||kind==='plus_7'||kind==='+7';

  if(kind==='call_today' && !duePassed) return 'today';
  // After +7 send — reply window stays on Contacted (waiting), not Follow-up tabs
  if(kind==='ladder_complete') return 'sent';

  // Scheduled future due → stay Contacted (today if sent today, else waiting)
  if(due && !duePassed){
    return last===today ? 'today' : 'sent';
  }

  // Due date passed (or legacy: no due + 3d since last send) → Follow-up tabs only
  if(duePassed || (!due && since>=3)){
    if(isPlus7Kind) return 'plus7';
    return 'plus3';
  }

  if(last===today) return 'today';
  // 1–2 days since send with no due yet
  return 'sent';
}

/** True while waiting on Contacted (not yet due for Follow-up +3/+7). */
export function contactQueueIsWaitingContacted(b){
  const bucket=contactQueueFollowBucket(b);
  return bucket==='today' || bucket==='sent';
}

export function contactQueueFollowMatch(b, filter){
  if(!filter) return true;
  return contactQueueFollowBucket(b)===filter;
}

export function getContactQueuePick() { return contactQueuePick; }
export function clearContactQueuePick() { contactQueuePick.clear(); }

export function scrollContactQueueTop() {
  const main = document.querySelector('.main');
  if (main) {
    main.scrollTop = 0;
    try { main.scrollTo({ top: 0, behavior: 'auto' }); } catch (_) { /* ignore */ }
  }
  const list = $('contactQueueList');
  if (list) {
    try { list.scrollIntoView({ block: 'start', behavior: 'auto' }); } catch (_) { /* ignore */ }
  }
  try { window.scrollTo(0, 0); } catch (_) { /* ignore */ }
}

const CQ_TABS = new Set([
  'all', 'selected', 'lined_up', 'ready', 'contacted', 'plus3', 'plus7', 'not_engaged', 'engaged', 'booking', 'cannot', 'connected',
]);

export function setContactQueueTab(tab) {
  state.contactQueueTab = CQ_TABS.has(tab) ? tab : 'all';
  // Update tab chrome immediately (don't wait for list render — deep-links need this).
  try { syncContactQueueTabs(); } catch (_) { /* list may be empty */ }
  requestAnimationFrame(() => {
    scrollContactQueueTop();
    setTimeout(scrollContactQueueTop, 40);
  });
}

function isContactedLikeTab(tab) {
  return tab === 'contacted' || tab === 'plus3' || tab === 'plus7';
}

export function setContactQueueSentChannels(chans) {
  const allowed = new Set(['whatsapp', 'instagram', 'email']);
  contactQueueSentChannels = new Set(
    [...(chans || [])].map((c) => String(c || '').toLowerCase()).filter((c) => allowed.has(c))
  );
}
export function getContactQueueSentChannels() {
  return contactQueueSentChannels;
}

export function contactQueueSentChannelMatch(b, chans) {
  const set = chans instanceof Set ? chans : new Set(chans || []);
  if (!set.size) return true;
  if (set.has('whatsapp') && b.whatsapp_sent) return true;
  if (set.has('instagram') && b.instagram_sent) return true;
  if (set.has('email') && b.email_sent) return true;
  return false;
}

/** Reload CQ list without changing panel or tab (mark / ready / booking stay put). */
async function refreshContactQueueStay(){
  await loadContactQueue({keepTab:true, force:true});
  renderContactQueueList();
}

/** Patch CQ row stage from promote/demote/confirm API prospect payload. */
function patchQueueLeadStage(row, prospect){
  if(!row || !prospect) return;
  if(prospect.stage) row.stage = prospect.stage;
  if(prospect.ready_for_contact != null) row.ready_for_contact = !!prospect.ready_for_contact;
  if(prospect.marked_for_contact != null) row.marked_for_contact = !!prospect.marked_for_contact;
  if(prospect.contacted != null) row.contacted = !!prospect.contacted;
  if(prospect.outreach_channel != null) row.outreach_channel = prospect.outreach_channel;
}

/** Keep Pipeline kanban in sync after CQ tab moves (flags + stage). */
function refreshPipelineAfterQueueMove(){
  if(typeof B.loadPipeline === 'function'){
    B.loadPipeline().catch(()=>{});
  }
}
export function setContactQueueQuery(q) { contactQueueQuery = q || ''; }
export function setContactQueueChannel(ch) { contactQueueChannel = ch || ''; }
export function setContactQueueFollowFilter(v) {
  const allowed = new Set(['', 'today', 'sent']);
  contactQueueFollowFilter = allowed.has(v || '') ? (v || '') : '';
}
export function getContactQueueFollowFilter() { return contactQueueFollowFilter; }
export function getContactQueueLocations() { return contactQueueLocations; }

function availableComposeChannels(b) {
  if (typeof B.availableComposeChannels === 'function') return B.availableComposeChannels(b);
  return composeChannels(b);
}


function leadHasBooking(b){
  return sharedLeadHasBooking(b);
}

/** Prep queue: marked, not ready, not contacted, not parks. */
export function contactQueueSelectedLeads(){
  return (state.contactQueueLeads||[]).filter(b=>
    b.marked_for_contact && !b.ready_for_contact && !b.contacted && !b.opt_out && !isCannotContact(b)
    && !leadHasBooking(b) && !isAlreadyConnected(b)
    && !(b.contacted || b.email_sent || b.whatsapp_sent || b.instagram_sent)
  );
}

/** Ready pool base: promoted, not contacted, not parked. */
function contactQueueReadyPoolLeads(){
  return (state.contactQueueLeads||[]).filter(b=>
    b.ready_for_contact && !b.contacted && !b.opt_out && !isCannotContact(b)
    && !leadHasBooking(b) && !isAlreadyConnected(b)
    && !(b.email_sent || b.whatsapp_sent || b.instagram_sent)
  );
}

/**
 * Promoted but not yet sendable (IG/WA/Email warm wait or follow-back hold).
 * Keeps "Ready to contact" for leads that can actually open Message.
 */
export function leadIsLinedUpWaiting(b){
  if(!b || !b.ready_for_contact) return false;
  if(b.opt_out || isCannotContact(b) || leadHasBooking(b) || isAlreadyConnected(b)) return false;
  if(b.contacted || b.email_sent || b.whatsapp_sent || b.instagram_sent) return false;
  if(b.ig_awaiting_follow_back) return true;
  const wait=b.ig_ready_wait;
  if(wait && wait.applies && wait.unlocked===false) return true;
  if(b.can_message===false){
    const reason=String(b.can_message_reason||'').toLowerCase();
    // Daily IG soft-DM cap stays on Ready (resets same day) — not Lined up.
    if(reason.includes('daily') || reason.includes('cap') || reason.includes('quota')) return false;
    return true;
  }
  return false;
}

/** Lined up: promoted · waiting for unlock before send. */
export function contactQueueLinedUpLeads(){
  return contactQueueReadyPoolLeads().filter((b) => leadIsLinedUpWaiting(b));
}

/** Messaging queue: ready + unlocked (can send cold message now). */
export function contactQueueReadyLeads(){
  return contactQueueReadyPoolLeads().filter((b) => !leadIsLinedUpWaiting(b));
}

/** Marked businesses whose first cold message was confirmed sent (not Engaged / Not engaged). */
export function contactQueueContactedLeads(){
  return (state.contactQueueLeads||[]).filter(b=>{
    if (b.opt_out || isCannotContact(b) || isAlreadyConnected(b) || isEngaged(b) || isNotEngaged(b)) return false;
    return !!(b.contacted || b.email_sent || b.whatsapp_sent || b.instagram_sent);
  });
}

/** Contacted leads still waiting — due date not passed yet (Contacted tab). */
export function contactQueueWaitingContactedLeads(){
  return contactQueueContactedLeads().filter((b) => contactQueueIsWaitingContacted(b));
}

/** Due Day 3 follow-ups only (date passed) — Follow-up +3 tab. */
export function contactQueuePlus3Leads(){
  return contactQueueContactedLeads().filter((b) => contactQueueFollowBucket(b) === 'plus3');
}

/** Due Day 7 follow-ups only (date passed) — Follow-up +7 tab. */
export function contactQueuePlus7Leads(){
  return contactQueueContactedLeads().filter((b) => contactQueueFollowBucket(b) === 'plus7');
}

/** After +7 sent + 3d no reply — manual Engaged or Lost. */
export function contactQueueNotEngagedLeads(){
  return (state.contactQueueLeads||[]).filter(b=>!b.opt_out && isNotEngaged(b));
}

/** Explicit Engaged (reply / interest) — leaves Contacted / +3 / +7 / Not engaged. */
export function contactQueueEngagedLeads(){
  return (state.contactQueueLeads||[]).filter(b=>!b.opt_out && isEngaged(b));
}

export function contactQueueConnectedLeads(){
  return (state.contactQueueLeads||[]).filter(b=>!b.opt_out && isAlreadyConnected(b));
}

export function availableOutreachChannels(b){
  // Match server _channel_facts + compose contactChannels (WA needs ≥8 digits).
  const c=contactChannels(b);
  return ['whatsapp','instagram','email'].filter(ch=>c[ch]);
}

/** Warm complete from ticks (do not trust a stale ig_warm_complete flag alone). Cap never applies here. */
export function igWarmTicksComplete(b){
  if(!b) return false;
  const followOnly = !!(b.ig_warm_follow_only || b.contacted || b.instagram_sent);
  if(followOnly) return !!b.ig_warm_follow;
  return !!(b.ig_warm_follow && (b.ig_warm_like || b.ig_warm_comment));
}

export function canPromoteReady(b){
  // IG soft-DM daily cap must NEVER block To contact → Ready (Confirm sent only).
  const ch=(b.outreach_channel||'').trim().toLowerCase();
  if(!ch) return {ok:false, reason:'Pick WhatsApp, Instagram, or Email first'};
  const avail=availableOutreachChannels(b);
  if(!avail.includes(ch)) return {ok:false, reason:`No ${ch} on this lead`};
  if(ch==='instagram'){
    if(!igWarmTicksComplete(b)){
      if(!b.ig_warm_follow){
        return {ok:false, reason:'Tick Follow (required) — Like+Comment alone is not enough'};
      }
      return {ok:false, reason:'Tick Like or Comment (need Follow + 1)'};
    }
  }
  return {ok:true, reason:''};
}

/** Keep queue channel flags aligned after business PATCH (response has no `channels`). */
function syncQueueLeadFromBusiness(row, updated){
  if(!row||!updated) return;
  Object.assign(row, updated);
  const c=contactChannels(row);
  row.channels={ email:!!c.email, whatsapp:!!c.whatsapp, instagram:!!c.instagram };
  row.has_booking=leadHasBooking(row);
}

/** Unreachable on WA / IG / both — dedicated Can't contact tab. */
export function contactQueueCannotLeads(){
  return (state.contactQueueLeads||[]).filter(b=>!b.opt_out && isCannotContact(b));
}

export function fillContactQueueLocationFilters(locations, keepCountry, keepCity){
  const countrySel=$('contactQueueCountry');
  const citySel=$('contactQueueCity');
  if(!countrySel||!citySel) return;
  const curCountry=keepCountry!=null?String(keepCountry):((countrySel.value||''));
  const curCity=keepCity!=null?String(keepCity):((citySel.value||''));
  contactQueueLocations=seedContactQueueLocations(locations||{}, curCountry, curCity, []);
  const countries=Object.keys(contactQueueLocations).sort((a,b)=>a.localeCompare(b));
  countrySel.innerHTML='<option value="">All countries</option>'+countries.map(c=>`<option value="${esc(c)}" ${c===curCountry?'selected':''}>${esc(c)}</option>`).join('');
  if(curCountry && [...countrySel.options].some(o=>o.value===curCountry)) countrySel.value=curCountry;
  else if(curCountry) countrySel.value='';
  const activeCountry=countrySel.value;
  const cities=activeCountry
    ? (contactQueueLocations[activeCountry]||[]).slice().sort((a,b)=>a.localeCompare(b))
    : [...new Set(Object.values(contactQueueLocations).flat())].sort((a,b)=>a.localeCompare(b));
  citySel.innerHTML='<option value="">All cities</option>'+cities.map(c=>`<option value="${esc(c)}" ${c===curCity?'selected':''}>${esc(c)}</option>`).join('');
  if(curCity && [...citySel.options].some(o=>o.value===curCity)) citySel.value=curCity;
  else if(curCity) citySel.value='';
}

export function contactQueueMatchQuery(b, q){
  if(!q) return true;
  const ch=b.channels||{};
  const hay=[
    b.name, b.city, b.country, b.category, b.email, b.phone, b.website, b.why,
    b.stage&&b.stage.name, b.stage&&b.stage.slug,
    ch.email?'email':'', ch.whatsapp?'whatsapp phone':'', ch.instagram?'instagram':''
  ].join(' ').toLowerCase();
  return q.split(/\s+/).filter(Boolean).every(tok=>hay.includes(tok));
}

export function contactQueueBookingLeads(){
  return (state.contactQueueLeads||[]).filter(b=>leadHasBooking(b));
}

export function contactQueueChannelMatch(b, ch){
  if(!ch) return true;
  const c=b.channels||{};
  const hasEmail=!!(c.email || b.email);
  const hasWa=!!(c.whatsapp || b.phone || b.international_phone);
  const hasIg=!!c.instagram;
  const hasWeb=!!(b.website||'').trim();
  // On Ready, hide IG follow-back holds when focusing WA/Email send work.
  if((ch==='email'||ch==='whatsapp') && state.contactQueueTab==='ready' && b.ig_awaiting_follow_back){
    return false;
  }
  if(ch==='email') return hasEmail;
  if(ch==='whatsapp') return hasWa;
  if(ch==='instagram') return hasIg;
  if(ch==='website') return hasWeb;
  if(ch==='no_email') return !hasEmail;
  if(ch==='no_website') return !hasWeb;
  if(ch==='ig_only') return hasIg && !hasEmail && !hasWa;
  return true;
}

export function contactQueueIsParked(b){
  // Marked / ready / booking / can't-contact / already-connected → sink to bottom of All tab
  return !!(b&&(b.marked_for_contact || b.ready_for_contact || leadHasBooking(b) || isCannotContact(b) || isAlreadyConnected(b)));
}

export function contactQueueVisibleLeads(){
  let base;
  if(state.contactQueueTab==='selected') base=contactQueueSelectedLeads();
  else if(state.contactQueueTab==='lined_up') base=contactQueueLinedUpLeads();
  else if(state.contactQueueTab==='ready') base=contactQueueReadyLeads();
  else if(state.contactQueueTab==='booking') base=contactQueueBookingLeads();
  else if(state.contactQueueTab==='plus3') base=contactQueuePlus3Leads();
  else if(state.contactQueueTab==='plus7') base=contactQueuePlus7Leads();
  else if(state.contactQueueTab==='not_engaged') base=contactQueueNotEngagedLeads();
  else if(state.contactQueueTab==='engaged') base=contactQueueEngagedLeads();
  else if(state.contactQueueTab==='contacted') base=contactQueueWaitingContactedLeads();
  else if(state.contactQueueTab==='cannot') base=contactQueueCannotLeads();
  else if(state.contactQueueTab==='connected') base=contactQueueConnectedLeads();
  else base=(state.contactQueueLeads||[]).slice();
  // All: ranked open leads first; prep/ready/booking parked at bottom
  if(state.contactQueueTab==='all'){
    base.sort((a,b)=>{
      const aPark=contactQueueIsParked(a);
      const bPark=contactQueueIsParked(b);
      if(aPark!==bPark) return aPark?1:-1;
      return (Number(b.rank_score)||0)-(Number(a.rank_score)||0);
    });
  } else if(state.contactQueueTab==='lined_up'){
    // Soonest unlock first so the queue isn't buried under long waits
    base.sort((a,b)=>{
      const aAt=(a.ig_ready_wait&&a.ig_ready_wait.unlocks_at)||a.ig_ready_at||a.updated_at||'';
      const bAt=(b.ig_ready_wait&&b.ig_ready_wait.unlocks_at)||b.ig_ready_at||b.updated_at||'';
      if(aAt!==bAt) return aAt<bAt?-1:1;
      return (Number(b.rank_score)||0)-(Number(a.rank_score)||0);
    });
  } else if(isContactedLikeTab(state.contactQueueTab) || state.contactQueueTab==='not_engaged' || state.contactQueueTab==='engaged' || state.contactQueueTab==='cannot' || state.contactQueueTab==='ready' || state.contactQueueTab==='connected'){
    base.sort((a,b)=>{
      const aAt=a.updated_at||a.last_contacted_at||'';
      const bAt=b.updated_at||b.last_contacted_at||'';
      if(aAt!==bAt) return aAt<bAt?1:-1;
      return (Number(b.rank_score)||0)-(Number(a.rank_score)||0);
    });
  }
  const ch=contactQueueChannel||(($('contactQueueChannel')&&$('contactQueueChannel').value)||'');
  if(ch) base=base.filter(b=>contactQueueChannelMatch(b,ch));
  if(state.contactQueueTab==='contacted' && contactQueueFollowFilter){
    base=base.filter(b=>contactQueueFollowMatch(b, contactQueueFollowFilter));
  }
  if(state.contactQueueTab==='contacted' && contactQueueSentChannels.size){
    base=base.filter(b=>contactQueueSentChannelMatch(b, contactQueueSentChannels));
  }
  const q=(contactQueueQuery||'').trim().toLowerCase();
  if(!q) return base;
  return base.filter(b=>contactQueueMatchQuery(b,q));
}

export function fillContactQueueModes(modes, active){
  const sel=$('contactQueueMode');
  if(!sel) return;
  contactQueueModes=modes||[];
  const cur=active||sel.value||'default';
  sel.innerHTML=contactQueueModes.map(m=>{
    const id=m.id||m.slug;
    const label=m.label||m.name||id;
    return `<option value="${esc(id)}" ${id===cur?'selected':''}>${esc(label)}</option>`;
  }).join('');
  if(cur && [...sel.options].some(o=>o.value===cur)) sel.value=cur;
}

export function renderContactQueueExplain(data){
  const box=$('contactQueueExplain');
  if(!box) return;
  const mode=contactQueueModes.find(m=>m.id===(data.mode||''))||{};
  const parts=(data.leads||[]).slice(0,3).map((b,i)=>`#${i+1} ${b.name||'—'} (${b.rank_score}) — ${b.why||'—'}`);
  const shown=esc(String(data.sample_size||0));
  const total=esc(String(data.total_candidates||0));
  box.innerHTML=`
    <div style="display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;align-items:flex-start">
      <div style="min-width:0;flex:1 1 220px">
        <div class="sub" style="margin:0 0 4px;text-transform:uppercase;letter-spacing:.04em;font-weight:700;font-size:11px">Ranking balance</div>
        <strong style="color:var(--text);font-size:15px">${esc(data.mode_label||mode.label||'Ranking')}</strong>
        <p class="hint" style="margin:6px 0 0">${esc(data.definition||mode.description||'')}</p>
      </div>
      <div style="display:flex;gap:18px;flex:0 0 auto">
        <div><div class="sub" style="margin:0">Showing</div><strong style="font-size:22px;letter-spacing:-.03em">${shown}</strong></div>
        <div><div class="sub" style="margin:0">In scope</div><strong style="font-size:22px;letter-spacing:-.03em">${total}</strong></div>
      </div>
    </div>
    <p class="hint" style="margin:12px 0 0"><strong style="color:var(--text)">Workflow:</strong> All → Mark to contact → pick channel (+ IG warm 2/3) → <strong>Lined up</strong> (warming) → <strong>Ready</strong> (send) → Confirm sent → <strong>Follow-up +3</strong> → <strong>Follow-up +7</strong>. Can't contact parks unreachable.</p>
    ${igCapBannerHtml()}
    ${parts.length?`<p class="hint" style="margin:8px 0 0"><strong style="color:var(--text)">Top why:</strong> ${esc(parts.join(' · '))}</p>`:''}
  `;
}

/** Cap blocks IG Confirm sent only — promote To contact → Ready stays allowed. */
function igCapBannerHtml(){
  const q=getIgOutreachQuota();
  if(!(q&&q.remaining<=0)) return '';
  const tz=q.timezone?` · ${esc(q.timezone)}`:'';
  return `<p class="hint" style="margin:8px 0 0" role="status"><strong style="color:var(--danger, #b42318)">IG soft DM daily cap hit</strong> (${esc(String(q.used))}/${esc(String(q.cap))}${tz}). You can still move <strong>To contact → Ready</strong>; Confirm sent unlocks when the daily quota resets.</p>`;
}

export function syncContactQueueSearchUi(){
  const wrap=$('contactQueueSearchWrap');
  const inp=$('contactQueueSearch');
  if(!wrap||!inp) return;
  wrap.classList.toggle('has-query', !!(inp.value||'').trim());
}

export function syncContactQueueTabs(){
  const q=(contactQueueQuery||'').trim().toLowerCase();
  const ch=contactQueueChannel||(($('contactQueueChannel')&&$('contactQueueChannel').value)||'');
  const follow=contactQueueFollowFilter||(($('contactQueueFollowFilter')&&$('contactQueueFollowFilter').value)||'');
  const sent=contactQueueSentChannels;
  const pass=(list, {applyFollow=false, applySent=false}={})=>list.filter(b=>{
    if(ch && !contactQueueChannelMatch(b,ch)) return false;
    if(applyFollow && follow && !contactQueueFollowMatch(b, follow)) return false;
    if(applySent && sent.size && !contactQueueSentChannelMatch(b, sent)) return false;
    if(q && !contactQueueMatchQuery(b,q)) return false;
    return true;
  });
  const allBase=state.contactQueueLeads||[];
  const selBase=contactQueueSelectedLeads();
  const linedBase=contactQueueLinedUpLeads();
  const readyBase=contactQueueReadyLeads();
  const bookBase=contactQueueBookingLeads();
  const contactedBase=contactQueueWaitingContactedLeads();
  const plus3Base=contactQueuePlus3Leads();
  const plus7Base=contactQueuePlus7Leads();
  const notEngagedBase=contactQueueNotEngagedLeads();
  const engagedBase=contactQueueEngagedLeads();
  const cannotBase=contactQueueCannotLeads();
  const connectedBase=contactQueueConnectedLeads();
  if($('contactQueueAllCount')) $('contactQueueAllCount').textContent=String(pass(allBase).length);
  if($('contactQueueSelectedCount')) $('contactQueueSelectedCount').textContent=String(pass(selBase).length);
  if($('contactQueueLinedUpCount')) $('contactQueueLinedUpCount').textContent=String(pass(linedBase).length);
  if($('contactQueueReadyCount')) $('contactQueueReadyCount').textContent=String(pass(readyBase).length);
  if($('contactQueueBookingCount')) $('contactQueueBookingCount').textContent=String(pass(bookBase).length);
  if($('contactQueueContactedCount')) $('contactQueueContactedCount').textContent=String(pass(contactedBase, {applyFollow:true, applySent:true}).length);
  if($('contactQueuePlus3Count')) $('contactQueuePlus3Count').textContent=String(pass(plus3Base).length);
  if($('contactQueuePlus7Count')) $('contactQueuePlus7Count').textContent=String(pass(plus7Base).length);
  if($('contactQueueNotEngagedCount')) $('contactQueueNotEngagedCount').textContent=String(pass(notEngagedBase).length);
  if($('contactQueueEngagedCount')) $('contactQueueEngagedCount').textContent=String(pass(engagedBase).length);
  if($('contactQueueCannotCount')) $('contactQueueCannotCount').textContent=String(pass(cannotBase).length);
  if($('contactQueueConnectedCount')) $('contactQueueConnectedCount').textContent=String(pass(connectedBase).length);
  const followField=$('contactQueueFollowField');
  if(followField) followField.hidden=state.contactQueueTab!=='contacted';
  const sentField=$('contactQueueSentChannelField');
  if(sentField) sentField.hidden=state.contactQueueTab!=='contacted';
  document.querySelectorAll('#contactQueueTabs [data-cq-tab]').forEach(btn=>{
    const on=btn.dataset.cqTab===state.contactQueueTab;
    btn.classList.toggle('active',on);
    btn.setAttribute('aria-selected', on?'true':'false');
  });
  const allBar=$('contactQueueBulkBar');
  const selBar=$('contactQueueSelectedBar');
  const linedBar=$('contactQueueLinedUpBar');
  const readyBar=$('contactQueueReadyBar');
  if(allBar) allBar.classList.toggle('show', state.contactQueueTab==='all' && contactQueuePick.size>0);
  if(selBar) selBar.classList.toggle('show', state.contactQueueTab==='selected' && selBase.length>0);
  if(linedBar) linedBar.classList.toggle('show', state.contactQueueTab==='lined_up' && linedBase.length>0);
  if(readyBar) readyBar.classList.toggle('show', state.contactQueueTab==='ready' && readyBase.length>0);
  if($('contactQueuePickCount')) $('contactQueuePickCount').textContent=contactQueuePick.size+' picked';
  if($('contactQueueSelectedHint')) $('contactQueueSelectedHint').textContent=selBase.length?`${selBase.length} in prep · pick channel, warm IG, then Ready`:'No leads in To contact yet';
  if($('contactQueueLinedUpHint')) $('contactQueueLinedUpHint').textContent=linedBase.length?`${linedBase.length} lined up · waiting for unlock`:'No lined-up leads';
  if($('contactQueueReadyHint')) $('contactQueueReadyHint').textContent=readyBase.length?`${readyBase.length} sendable · message from here`:'No leads unlocked to send yet — check Lined up';
  if($('contactQueueMessageNext')) $('contactQueueMessageNext').disabled=!readyBase.length;
}

export function mapsUrlFor(b){
  const direct=(b&&b.google_maps_url||'').trim();
  if(direct) return direct;
  const q=[b&&b.name,b&&b.address,b&&b.city,b&&b.country].filter(Boolean).join(' ').trim();
  if(!q) return '';
  return 'https://www.google.com/maps/search/?api=1&query='+encodeURIComponent(q);
}

export function channelTagsHtml(b){
  const ch=b.channels||{};
  const tags=[
    {on:!!(ch.email||b.email), cls:'email', label:'#email'},
    {on:!!(ch.whatsapp||b.phone||b.international_phone), cls:'wa', label:'#whatsapp'},
    {on:!!ch.instagram, cls:'ig', label:'#instagram'},
    {on:!!(b.website||'').trim(), cls:'web', label:'#website'},
    {on:!!(b.has_booking||(b.current_booking_software||'').trim()), cls:'web', label:'#booking'}
  ];
  return tags.map(t=>`<span class="ch-tag ${t.cls}${t.on?'':' off'}">${t.label}</span>`).join(' ');
}

function igReadyWaitChipHtml(b){
  const wait=b&&b.ig_ready_wait;
  if(!wait||!wait.applies||wait.unlocked!==false) return '';
  const tip=esc(wait.reason||'Warming — soft ask not unlocked yet');
  return `<span class="ch-tag" title="${tip}">${tip}</span>`;
}

function composeChosenChannelButtonHtml(b){
  const ch=(b.outreach_channel||'').trim().toLowerCase();
  if(!ch) return '';
  const short={whatsapp:'WA',email:'Email',instagram:'IG'};
  const label=short[ch]||channelLabel(ch);
  // Messaging gates only (parks / hold / Ready wait / daily cap / warm) — never promote-Ready.
  const blockReason=igSoftSendBlockReason(b, ch)||(b.can_message===false?(b.can_message_reason||'Cannot message yet'):'')||'';
  const tip=blockReason
    ? esc(blockReason)
    : `Open ${channelLabel(ch)} compose`;
  return `<button type="button" class="primary" data-compose-queue="${b.id}" data-compose-channel="${ch}" data-block-reason="${esc(blockReason)}" ${blockReason?'disabled':''} title="${tip}">${label}</button>`;
}

/** Open existing Contacts → Instagram URL field (validated + locked on save). */
function prepAddIgHtml(b){
  const c=contactChannels(b);
  if(c.instagram) return '';
  return `<button type="button" data-cq-add-ig="${b.id}" title="Opens Contacts → Instagram URL (validated before save)">Add IG</button>`;
}

function prepChannelPickerHtml(b){
  const avail=availableOutreachChannels(b);
  const cur=(b.outreach_channel||'').trim().toLowerCase();
  const labels={whatsapp:'WA',instagram:'IG',email:'Email'};
  if(!avail.length){
    const findIg=(b.website||'').trim()
      ? `<button type="button" data-cq-ig-discover="${b.id}" title="Find Instagram on website">Find IG</button>`
      : '';
    return `<span class="cq-prep-hint" title="Add IG opens Contacts → Instagram URL, or Find IG on website">No WA / IG / Email — Add IG or Open → Contacts</span>${findIg}`;
  }
  const pills=avail.map(ch=>{
    const on=cur===ch?'primary':'';
    return `<button type="button" class="${on}" data-cq-channel="${b.id}" data-channel="${ch}" title="Outreach via ${channelLabel(ch)}">${labels[ch]||ch}</button>`;
  }).join('');
  const findIg=!avail.includes('instagram') && (b.website||'').trim()
    ? `<button type="button" data-cq-ig-discover="${b.id}" title="Find Instagram on website">${igDiscoverStarted.has(String(b.id))?'Finding IG…':'Find IG'}</button>`
    : '';
  return pills+findIg;
}

function prepWarmChecklistHtml(b){
  if((b.outreach_channel||'').trim().toLowerCase()!=='instagram') return '';
  const ticks=[
    {f:'ig_warm_follow', lab:'Follow'},
    {f:'ig_warm_like', lab:'Like'},
    {f:'ig_warm_comment', lab:'Comment'},
  ];
  return `<span class="cq-warm-inline" title="Follow + like or comment">${ticks.map(t=>
    `<label class="cq-warm-tick"><input type="checkbox" data-cq-warm="${b.id}" data-warm-field="${t.f}" ${b[t.f]?'checked':''}> ${t.lab}</label>`
  ).join('')}</span>`;
}

function prepReadyButtonHtml(b){
  const gate=canPromoteReady(b);
  const tip=gate.ok
    ? 'Move to Ready to contact (daily IG soft-DM cap does not block this)'
    : (gate.reason||'Finish channel + IG warm first');
  // Keep clickable when blocked so toast always surfaces the real gate (not silent disabled).
  const blockedCls=gate.ok?'':' is-blocked';
  const hint=gate.ok?'':`<span class="cq-gate-hint" role="status">${esc(gate.reason||'Not ready')}</span>`;
  return `<button type="button" class="primary${blockedCls}" data-cq-promote="${b.id}" data-gate-ok="${gate.ok?'1':'0'}" data-gate-reason="${esc(gate.reason||'')}" aria-disabled="${gate.ok?'false':'true'}" title="${esc(tip)}">Ready to contact</button>${hint}`;
}

/** Open WA / Open IG for prep (warm + reachability) — not compose/messaging. */
function prepOpenAppsHtml(b){
  const c=contactChannels(b);
  const bits=[];
  if(c.whatsapp){
    bits.push(`<button type="button" data-cq-open-wa="${b.id}" title="Open WhatsApp (web or app)">Open WA</button>`);
  }
  if(c.instagram){
    bits.push(`<button type="button" data-cq-open-ig="${b.id}" title="Open Instagram profile (web or app)">Open IG</button>`);
  }
  return bits.join('');
}

async function promptCannotContact(id){
  const form=await uiForm({
    title:"Can't contact",
    message:'Park this lead when WhatsApp, Instagram, or both are unreachable. They move to the Can\'t contact tab.',
    confirmLabel:'Save',
    fields:[
      {
        name:'via',
        label:'Channel',
        type:'select',
        required:true,
        value:'both',
        options:[
          {value:'whatsapp',label:'WhatsApp only'},
          {value:'instagram',label:'Instagram only'},
          {value:'both',label:'WhatsApp + Instagram'},
        ],
      },
      {
        name:'notes',
        label:'Note (optional)',
        type:'textarea',
        rows:3,
        placeholder:'e.g. WA number invalid · IG DMs closed',
      },
    ],
  });
  if(!form) return;
  try{
    const updated=await markCannotContact(id, { via: form.via, notes: form.notes||'' });
    const row=state.contactQueueLeads.find(x=>String(x.id)===String(id));
    if(row && updated) Object.assign(row, updated);
    else if(row){
      row.cannot_contact=true;
      row.cannot_contact_via=form.via;
      row.marked_for_contact=true;
      row.contacted=false;
    }
    await loadContactQueue({keepTab:true, force:true});
    toast(`Can't contact · ${cannotViaLabel(form.via)}`);
  }catch(e){ toast(e.message,true); }
}

async function promptAlreadyConnected(id){
  let siblings=[];
  try{
    const res=await fetchSameContactSiblings(id);
    siblings=res&&res.siblings||[];
  }catch(_){ siblings=[]; }
  const options=siblings.map(s=>{
    const shared=(s.shared_channels||[]).join('+')||'shared';
    const where=[s.city,s.country].filter(Boolean).join(', ');
    const flag=s.contacted?' · contacted':'';
    return {
      value:String(s.id),
      label:`#${s.id} ${s.name||'—'}${where?` · ${where}`:''} (${shared})${flag}`,
    };
  });
  options.push({value:'__manual__',label:'Enter primary ID manually…'});
  const form=await uiForm({
    title:'Already connected',
    message:'Same brand, other location — shared IG / WhatsApp / email already used on a primary. Parks this Ready lead.',
    confirmLabel:'Park',
    fields:[
      {
        name:'primary_pick',
        label:'Primary lead',
        type:'select',
        required:true,
        value:options[0]?options[0].value:'__manual__',
        options:options.length?options:[{value:'__manual__',label:'Enter primary ID manually…'}],
      },
      {
        name:'primary_id',
        label:'Primary ID (if manual)',
        type:'number',
        placeholder:'Business id of the location you already message',
      },
      {
        name:'notes',
        label:'Note (optional)',
        type:'textarea',
        rows:2,
        placeholder:'e.g. same IG as Downtown location',
      },
    ],
  });
  if(!form) return;
  let primaryId=form.primary_pick==='__manual__'?Number(form.primary_id):Number(form.primary_pick);
  if(!primaryId||!Number.isFinite(primaryId)){
    toast('Pick or enter a primary lead id',true);
    return;
  }
  try{
    const updated=await markAlreadyConnected(id, { primary_id: primaryId, notes: form.notes||'' });
    const row=state.contactQueueLeads.find(x=>String(x.id)===String(id));
    if(row){
      row.already_connected=true;
      row.already_connected_primary_id=primaryId;
      row.ready_for_contact=false;
      row.can_message=false;
      if(updated&&updated.prospect) Object.assign(row, updated.prospect, {
        already_connected:true,
        already_connected_primary_id:primaryId,
        ready_for_contact:false,
      });
    }
    await refreshContactQueueStay();
    toast(`Already connected → primary #${primaryId}`);
  }catch(e){ toast(e.message,true); }
}

function queueDiscoverInstagramForVisible(leads){
  const need=(leads||[]).filter((b)=>leadNeedsIgDiscover(b) && !igDiscoverStarted.has(String(b.id))).slice(0, 8);
  if(!need.length) return;
  const onQueueTab=state.contactQueueTab==='selected' || state.contactQueueTab==='lined_up' || state.contactQueueTab==='ready';
  need.forEach((b)=>{
    const id=String(b.id);
    igDiscoverStarted.add(id);
    discoverInstagram(b.id).then((res)=>{
      const row=state.contactQueueLeads.find((x)=>String(x.id)===id);
      if(res.found && res.instagram && row) applyDiscoveredIg(row, res.instagram);
      else igDiscoverStarted.delete(id);
      if(onQueueTab) renderContactQueueList();
    }).catch(()=>{
      igDiscoverStarted.delete(id);
      if(onQueueTab) renderContactQueueList();
    });
  });
  if(onQueueTab) renderContactQueueList();
}

function sentChannelsHtml(b){
  const bits=[];
  if(b.whatsapp_sent) bits.push('<span class="ch-tag wa">WA sent</span>');
  if(b.email_sent) bits.push('<span class="ch-tag email">Email sent</span>');
  if(b.instagram_sent) bits.push('<span class="ch-tag ig">IG sent</span>');
  if(b.follow_up_3_sent) bits.push('<span class="ch-tag" title="Day 3 follow-up confirm-sent">+3 sent</span>');
  if(b.follow_up_7_sent) bits.push('<span class="ch-tag" title="Day 7 follow-up confirm-sent">+7 sent</span>');
  if(!bits.length && b.contacted) bits.push('<span class="badge contacted">Contacted</span>');
  return bits.join(' ');
}

export function renderContactQueueList(){
  const list=$('contactQueueList');
  if(!list) return;
  syncContactQueueTabs();
  const isSelected=state.contactQueueTab==='selected';
  const isLinedUp=state.contactQueueTab==='lined_up';
  const isReady=state.contactQueueTab==='ready';
  const isBooking=state.contactQueueTab==='booking';
  const isPlus3=state.contactQueueTab==='plus3';
  const isPlus7=state.contactQueueTab==='plus7';
  const isNotEngagedTab=state.contactQueueTab==='not_engaged';
  const isEngagedTab=state.contactQueueTab==='engaged';
  const isContacted=state.contactQueueTab==='contacted' || isPlus3 || isPlus7;
  const isCannot=state.contactQueueTab==='cannot';
  const isConnected=state.contactQueueTab==='connected';
  const leads=contactQueueVisibleLeads();
  const q=(contactQueueQuery||'').trim();
  const pagerHost=ensurePagerHost(list,'contactQueuePager');
  const tabLabel=isSelected?'To contact':(isLinedUp?'Lined up':(isReady?'Ready to contact':(isBooking?'Has booking':(isPlus3?'Follow-up +3':(isPlus7?'Follow-up +7':(isNotEngagedTab?'Not engaged':(isEngagedTab?'Engaged':(state.contactQueueTab==='contacted'?'Contacted':(isCannot?"Can't contact":(isConnected?'Already connected':'All'))))))))));
  if(!leads.length){
    if(q || contactQueueChannel || (state.contactQueueTab==='contacted' && (contactQueueFollowFilter || contactQueueSentChannels.size))){
      list.innerHTML=`<div class="empty-card">No matches on <strong>${tabLabel}</strong> for this search/filter.</div>`;
    }else{
      list.innerHTML=isSelected
        ? '<div class="empty-card">Nothing in prep yet. On <strong>All</strong>, pick leads and use <strong>Mark to contact</strong>.</div>'
        : isLinedUp
          ? '<div class="empty-card">Nothing lined up. After <strong>Ready to contact</strong> on To contact, leads wait here until warm unlock / follow-back — then they move to <strong>Ready to contact</strong> to send.</div>'
        : isReady
          ? '<div class="empty-card">Nothing sendable yet. Leads still warming sit on <strong>Lined up</strong>. On <strong>To contact</strong>, finish channel + warm, then promote.</div>'
        : isBooking
          ? '<div class="empty-card">No leads marked as already having booking. Use <strong>Has booking</strong> on Discover or All.</div>'
          : isPlus3
            ? '<div class="empty-card">No Day 3 follow-ups due. After cold Confirm sent, leads land here when +3 is due — use <strong>Follow-up</strong> then Confirm sent.</div>'
          : isPlus7
            ? '<div class="empty-card">No Day 7 follow-ups due. After a +3 Follow-up Confirm sent, leads land here when +7 is due.</div>'
          : isNotEngagedTab
            ? '<div class="empty-card">No Not engaged leads. After +7 Confirm sent, leads move here if still silent after 3 days — use <strong>Engaged</strong> or <strong>Lost</strong>.</div>'
          : isEngagedTab
            ? '<div class="empty-card">No engaged leads yet. On <strong>Contacted</strong> / Follow-up / Not engaged, use <strong>Engaged</strong> when they reply — saves their response here.</div>'
          : state.contactQueueTab==='contacted'
            ? '<div class="empty-card">No waiting Contacted leads. After Confirm sent they stay here until the follow-up <strong>due date</strong>, then move to <strong>Follow-up +3</strong> / <strong>+7</strong>.</div>'
          : isCannot
            ? '<div class="empty-card">No parked leads. On <strong>To contact</strong> or <strong>Ready</strong>, use <strong>Can\'t contact</strong> when unreachable.</div>'
          : isConnected
            ? '<div class="empty-card">No already-connected parks. On <strong>Ready</strong>, use <strong>Already connected</strong> when the shared IG/WA/email is another location.</div>'
          : '<div class="empty-card">No leads match this ranking mode. Try Balanced, or Discover + star prospects first.</div>';
    }
    if(pagerHost) pagerHost.innerHTML='';
    return;
  }
  const slice=pageSlice(leads, 'contactQueue:'+state.contactQueueTab);
  list.innerHTML=slice.items.map((b,i)=>{
    const whyParts=(b.why_parts&&b.why_parts.length)?b.why_parts:String(b.why||'').split(',').map(s=>s.trim()).filter(Boolean);
    const chips=whyParts.map(w=>`<span class="chip ok">${esc(w)}</span>`).join('');
    const picked=contactQueuePick.has(String(b.id));
    const already=!!b.marked_for_contact;
    const isReadyLead=!!b.ready_for_contact;
    const hasBook=!!(b.has_booking||(b.current_booking_software||'').trim());
    const rankNo=slice.start+i+1;
    const mapsUrl=mapsUrlFor(b);
    const noCheck=isSelected||isLinedUp||isReady||isBooking||isContacted||isNotEngagedTab||isEngagedTab||isCannot||isConnected;
    const checkCell=noCheck?'':`<div class="checkcol"><input type="checkbox" data-cq-pick="${b.id}" ${picked?'checked':''} aria-label="Pick ${esc(b.name||'lead')}"></div>`;
    const holdOn=!!b.ig_awaiting_follow_back;
    let actions='';
    if(isSelected){
      actions=`
        <div class="cq-prep">${prepChannelPickerHtml(b)} ${prepAddIgHtml(b)} ${prepWarmChecklistHtml(b)}</div>
        ${prepOpenAppsHtml(b)}
        ${prepReadyButtonHtml(b)}
        <button type="button" data-cq-booking="${b.id}" data-booking-on="1">Has booking</button>
        <button type="button" data-cq-cannot="${b.id}">Can't contact</button>
        <button type="button" data-open-prospect="${b.id}">Open</button>
        <button type="button" data-cq-unmark="${b.id}">Remove</button>`;
    }else if(isLinedUp){
      const waitReason=(b.ig_ready_wait&&b.ig_ready_wait.reason)||b.can_message_reason||'Waiting to unlock';
      actions=`
        ${igReadyWaitChipHtml(b)}
        ${holdOn?'<span class="ch-tag" title="Waiting for follow-back">Awaiting follow-back</span>':`<span class="ch-tag" title="${esc(waitReason)}">${esc(waitReason)}</span>`}
        <button type="button" data-cq-already-connected="${b.id}">Already connected</button>
        <button type="button" data-cq-ig-hold="${b.id}" data-awaiting="${holdOn?'0':'1'}">${holdOn?'Clear follow-back hold':'Awaiting follow-back'}</button>
        <button type="button" data-cq-booking="${b.id}" data-booking-on="1">Has booking</button>
        <button type="button" data-cq-demote="${b.id}">Demote</button>
        <button type="button" data-cq-cannot="${b.id}">Can't contact</button>
        <button type="button" data-open-prospect="${b.id}">Open</button>`;
    }else if(isReady){
      actions=`
        ${composeChosenChannelButtonHtml(b)}
        <button type="button" data-cq-already-connected="${b.id}">Already connected</button>
        <button type="button" data-cq-ig-hold="${b.id}" data-awaiting="${holdOn?'0':'1'}">${holdOn?'Clear follow-back hold':'Awaiting follow-back'}</button>
        <button type="button" data-cq-booking="${b.id}" data-booking-on="1">Has booking</button>
        <button type="button" data-cq-demote="${b.id}">Demote</button>
        <button type="button" data-cq-cannot="${b.id}">Can't contact</button>
        <button type="button" data-open-prospect="${b.id}">Open</button>`;
    }else if(isBooking){
      actions=`
        <button type="button" data-open-prospect="${b.id}">Open</button>
        <button type="button" data-cq-booking="${b.id}" data-booking-on="0">Clear booking</button>`;
    }else if(isNotEngagedTab){
      actions=`
        ${sentChannelsHtml(b)}
        <button type="button" class="primary" data-cq-engaged="${b.id}">Engaged</button>
        <button type="button" data-cq-lost="${b.id}">Lost</button>
        <button type="button" data-open-prospect="${b.id}">Open</button>`;
    }else if(isEngagedTab){
      const reply=(b.customer_response||'').trim();
      actions=`
        ${reply?`<span class="ch-tag" title="Customer response">${esc(reply.length>80?reply.slice(0,80)+'…':reply)}</span>`:''}
        <button type="button" data-open-prospect="${b.id}">Open</button>`;
    }else if(isContacted){
      const badge=b.follow_up_badge&&b.follow_up_badge.label
        ?`<span class="ch-tag" title="Follow-up">${esc(b.follow_up_badge.label)}</span>`
        :'';
      const preferredCh=esc((b.outreach_channel||'').trim()||preferredColdChannel(b)||'');
      const fuBucket=contactQueueFollowBucket(b);
      const fuBtn=(fuBucket==='plus3'||fuBucket==='plus7')
        ?`<button type="button" data-cq-follow-send="${b.id}" title="Compose follow-up — Confirm sent; system schedules the next step (+3 then +7)">Follow-up</button>`
        :'';
      actions=`
        ${badge}
        <button type="button" class="primary" data-compose-queue="${b.id}" data-compose-channel="${preferredCh}" title="Open compose">Message</button>
        ${fuBtn}
        <button type="button" data-cq-engaged="${b.id}">Engaged</button>
        <button type="button" data-open-prospect="${b.id}">Open</button>`;
    }else if(isCannot){
      const via=cannotViaLabel(cannotContactVia(b));
      actions=`
        <button type="button" class="primary" data-cq-clear-cannot="${b.id}">Back to queue</button>
        <button type="button" data-open-prospect="${b.id}">Open</button>
        <span class="ch-tag" title="Unreachable">${esc(via)}</span>`;
    }else if(isConnected){
      const prim=alreadyConnectedPrimaryId(b);
      actions=`
        <button type="button" class="primary" data-cq-clear-connected="${b.id}">Back to queue</button>
        <button type="button" data-open-prospect="${b.id}">Open</button>
        ${prim?`<span class="ch-tag" title="Primary">Primary #${esc(String(prim))}</span>`:''}`;
    }else{
      const markLabel=isReadyLead?(leadIsLinedUpWaiting(b)?'On Lined up':'On Ready'):(already?'On To contact':'Mark to contact');
      actions=`
        <button type="button" class="primary" data-cq-mark="${b.id}" ${already||isReadyLead||isAlreadyConnected(b)?'disabled':''}>${markLabel}</button>
        <button type="button" data-cq-booking="${b.id}" data-booking-on="${hasBook?'0':'1'}">${hasBook?'Clear booking':'Has booking'}</button>
        <button type="button" data-open-prospect="${b.id}">Open</button>`;
    }
    const contactedBadge=isContacted?` ${sentChannelsHtml(b)}`:'';
    const cannotBadge=isCannot?` <span class="badge">${esc(cannotViaLabel(cannotContactVia(b)))}</span>`:(isCannotContact(b)&&!isSelected&&!isReady?` <span class="badge">Can't contact</span>`:'');
    const connectedBadge=isConnected||isAlreadyConnected(b)?` <span class="badge">Connected</span>`:'';
    const stageBadge=isReadyLead&&!isReady&&!isContacted&&!isCannot&&!isConnected?' <span class="badge queue">Ready</span>'
      :(already&&!isSelected&&!isReady&&!isContacted&&!isCannot&&!isConnected?' <span class="badge queue">To contact</span>':'');
    const warmGate=isSelected&&(b.outreach_channel||'')==='instagram'?canPromoteReady(b):null;
    const warmChip=warmGate
      ?(warmGate.ok
        ?' <span class="cq-warm-chip done" title="Warm ready (Follow + like or comment)">Warm ✓</span>'
        :` <span class="cq-warm-chip" title="${esc(warmGate.reason||'Need Follow + like or comment')}">Warm –</span>`)
      :'';
    return `
    <article class="queue-lead ${noCheck?'no-check':''}" data-row="${b.id}" data-maps="${esc(mapsUrl)}" title="${mapsUrl?'Open Google Maps':''}">
      ${checkCell}
      <div class="queue-rank meta" style="min-width:48px;align-items:flex-start"><strong style="font-size:18px">#${rankNo}</strong><span class="sub">${esc(String(b.rank_score))}</span></div>
      <div class="queue-body">
        <div class="biz">${esc(b.name||'—')}${stageBadge}${hasBook?' <span class="badge">Booking</span>':''}${warmChip}${contactedBadge}${cannotBadge}${connectedBadge}</div>
        <div class="sub"><span>${esc(b.country||'—')}</span> · <span>${esc(b.city||'—')}</span> · ${esc((b.stage&&b.stage.name)||'—')}${(b.outreach_channel)?` · ${esc(b.outreach_channel)}`:''}</div>
        <div class="reach" style="margin-top:6px;display:flex;flex-wrap:wrap;gap:4px">${channelTagsHtml(b)}</div>
        <div class="reach" style="margin-top:6px">${chips||`<span class="chip">${esc(b.why||'ranked')}</span>`}</div>
      </div>
      <div class="actions">${actions}
      </div>
    </article>`;
  }).join('');
  renderPager(pagerHost, slice, renderContactQueueList);
  queueDiscoverInstagramForVisible(slice.items);
  list.querySelectorAll('[data-cq-pick]').forEach(inp=>inp.addEventListener('change',()=>{
    const id=String(inp.dataset.cqPick);
    if(inp.checked) contactQueuePick.add(id); else contactQueuePick.delete(id);
    syncContactQueueTabs();
  }));
  list.querySelectorAll('[data-open-prospect]').forEach(btn=>btn.addEventListener('click',ev=>{
    ev.stopPropagation();
    B.openProspectById(btn.dataset.openProspect);
  }));
  list.querySelectorAll('[data-compose-queue]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    if(btn.disabled){
      const reason=(btn.dataset.blockReason||btn.title||'').trim();
      toast(
        reason
          ? (/daily cap/i.test(reason)
            ? `${reason}. To contact → Ready still works — messaging unlocks when the daily quota resets.`
            : reason)
          : 'Cannot open message yet',
        true,
      );
      return;
    }
    const id=btn.dataset.composeQueue;
    const lead=state.contactQueueLeads.find(x=>String(x.id)===String(id));
    if(!lead){ toast('Lead not in queue',true); return; }
    const preferred=preferredColdChannel(lead, btn.dataset.composeChannel||'');
    try{
      const opts={};
      const kind=String((lead.follow_up_kind)||'').trim().toLowerCase();
      const contacted=!!(lead.contacted||lead.email_sent||lead.whatsapp_sent||lead.instagram_sent);
      if(contacted && (kind==='plus3'||kind==='plus7'||kind==='plus_7'||kind==='+7')){
        opts.preferFollowUp=true;
        opts.followUpPurpose=kind==='plus7'||kind==='plus_7'||kind==='+7'?'follow_up_7':'follow_up_3';
      }
      await B.openCompose(lead, preferred, opts);
    }catch(e){ toast(e.message,true); }
  }));
  list.querySelectorAll('[data-cq-follow-send]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    const id=btn.dataset.cqFollowSend;
    const lead=state.contactQueueLeads.find(x=>String(x.id)===String(id));
    if(!lead){ toast('Lead not in queue',true); return; }
    if(typeof B.openCompose!=='function'){ toast('Compose unavailable',true); return; }
    const preferred=(lead.outreach_channel||'').trim()||preferredColdChannel(lead);
    try{
      // Date is system-owned on confirm-sent; compose only prefers follow-up templates.
      const kind=String((lead.follow_up_kind)||'').trim().toLowerCase();
      const purpose=kind==='plus7'||kind==='plus_7'||kind==='+7'?'follow_up_7':'follow_up_3';
      await B.openCompose(lead, preferred, { preferFollowUp: true, followUpPurpose: purpose });
      toast('Follow-up compose — Confirm sent; system schedules the next step');
    }catch(e){ toast(e.message,true); }
  }));
  list.querySelectorAll('[data-cq-open-wa]').forEach(btn=>btn.addEventListener('click',ev=>{
    ev.stopPropagation();
    const lead=state.contactQueueLeads.find(x=>String(x.id)===String(btn.dataset.cqOpenWa));
    if(!lead){ toast('Lead not in queue',true); return; }
    const digits=phoneDigits(lead);
    if(digits.length<8){ toast('No phone on this lead',true); return; }
    if(typeof B.openWhatsAppChat==='function') B.openWhatsAppChat(digits, '');
    else toast('WhatsApp open unavailable',true);
  }));
  list.querySelectorAll('[data-cq-open-ig]').forEach(btn=>btn.addEventListener('click',ev=>{
    ev.stopPropagation();
    const lead=state.contactQueueLeads.find(x=>String(x.id)===String(btn.dataset.cqOpenIg));
    if(!lead){ toast('Lead not in queue',true); return; }
    const ig=((lead.social_links||{}).instagram)||'';
    const handle=instagramHandle(ig);
    if(!ig && !handle){ toast('No Instagram on this lead',true); return; }
    if(typeof B.openInstagramProfile==='function'){
      B.openInstagramProfile(ig, handle, lead.name||'');
    }else toast('Instagram open unavailable',true);
  }));
  list.querySelectorAll('[data-cq-mark]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    if(btn.disabled) return;
    try{
      await markContactQueueIds([btn.dataset.cqMark], true);
      await loadContactQueue({keepTab:true, force:true});
      toast('Added to To contact — staying on All');
    }catch(e){ toast(e.message,true); }
  }));
  list.querySelectorAll('[data-cq-unmark]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    try{
      const id=btn.dataset.cqUnmark;
      const before=state.contactQueueLeads.find(x=>String(x.id)===String(id));
      await markContactQueueIds([id], false);
      await loadContactQueue({keepTab:true, force:true});
      const back=isFreshDiscoverLead({...(before||{}), marked_for_contact:false});
      toast(back?'Removed from To contact — back in Discover':'Removed from To contact');
      if(back && typeof B.reloadDiscover==='function') B.reloadDiscover().catch(()=>{});
    }catch(e){ toast(e.message,true); }
  }));
  list.querySelectorAll('[data-cq-revert]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    const ok=await uiConfirm({
      title:'Back to Ready?',
      message:'Clears Contacted / channel-sent flags and returns this lead to Ready to contact (keeps channel + warm).',
      confirmLabel:'Move back',
      danger:false
    });
    if(!ok) return;
    try{
      await api('/api/sales/prospects/'+btn.dataset.cqRevert+'/revert-to-contact',{method:'POST',body:{}});
      await loadContactQueue({keepTab:true, force:true});
      toast('Moved back to Ready to contact');
    }catch(e){ toast(e.message,true); }
  }));
  list.querySelectorAll('[data-cq-channel]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    const id=btn.dataset.cqChannel;
    const ch=btn.dataset.channel;
    try{
      const updated=await api('/api/businesses/'+id,{method:'PATCH',body:{outreach_channel:ch}});
      const row=state.contactQueueLeads.find(x=>String(x.id)===String(id));
      if(row&&updated) syncQueueLeadFromBusiness(row, updated);
      else if(row){
        row.outreach_channel=ch;
        if(ch==='instagram'&&!canPromoteReady({...row,outreach_channel:ch}).ok) row.ready_for_contact=false;
        syncQueueLeadFromBusiness(row, row);
      }
      renderContactQueueList();
      toast('Channel: '+channelLabel(ch));
    }catch(e){ toast(e.message,true); }
  }));
  list.querySelectorAll('[data-cq-warm]').forEach(inp=>inp.addEventListener('change',async ev=>{
    ev.stopPropagation();
    const id=inp.dataset.cqWarm;
    const field=inp.dataset.warmField;
    const row=state.contactQueueLeads.find(x=>String(x.id)===String(id));
    // Optimistic tick + recompute complete so Ready unlocks immediately (avoids PATCH race).
    if(row){
      row[field]=!!inp.checked;
      row.ig_warm_complete=igWarmTicksComplete(row);
    }
    try{
      const body={[field]:!!inp.checked};
      const updated=await api('/api/businesses/'+id,{method:'PATCH',body});
      if(row&&updated){
        // Merge server warm flags but keep local tick just set (outrunning responses).
        row.ig_warm_follow = field==='ig_warm_follow' ? !!inp.checked : !!updated.ig_warm_follow;
        row.ig_warm_like = field==='ig_warm_like' ? !!inp.checked : !!updated.ig_warm_like;
        row.ig_warm_comment = field==='ig_warm_comment' ? !!inp.checked : !!updated.ig_warm_comment;
        row.ig_warm_follow_only = !!updated.ig_warm_follow_only;
        row.ig_warm_complete = igWarmTicksComplete(row);
        if(updated.outreach_channel!=null) row.outreach_channel=updated.outreach_channel;
        syncQueueLeadFromBusiness(row, {
          ...updated,
          ig_warm_follow: row.ig_warm_follow,
          ig_warm_like: row.ig_warm_like,
          ig_warm_comment: row.ig_warm_comment,
          ig_warm_complete: row.ig_warm_complete,
        });
      }
      renderContactQueueList();
    }catch(e){
      inp.checked=!inp.checked;
      if(row){
        row[field]=!!inp.checked;
        row.ig_warm_complete=igWarmTicksComplete(row);
      }
      toast(e.message,true);
      renderContactQueueList();
    }
  }));
  list.querySelectorAll('[data-cq-promote]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    const id=btn.dataset.cqPromote;
    const row=state.contactQueueLeads.find(x=>String(x.id)===String(id));
    const gate=canPromoteReady(row||{});
    if(!gate.ok || btn.dataset.gateOk==='0'){
      toast(gate.reason || btn.dataset.gateReason || 'Finish channel + IG warm first', true);
      return;
    }
    try{
      const res=await api('/api/sales/prospects/'+id+'/promote-ready',{method:'POST',body:{}});
      if(row){
        row.ready_for_contact=true;
        row.marked_for_contact=true;
        if(res&&res.outreach_channel!=null) row.outreach_channel=res.outreach_channel;
        if(res&&res.ig_ready_at!=null) row.ig_ready_at=res.ig_ready_at;
        if(res&&res.ig_ready_wait) row.ig_ready_wait=res.ig_ready_wait;
        if(res&&res.can_message!=null) row.can_message=!!res.can_message;
        if(res&&res.can_message_reason!=null) row.can_message_reason=res.can_message_reason||'';
        if(res&&res.prospect){
          patchQueueLeadStage(row, res.prospect);
          if(res.prospect.can_message!=null) row.can_message=!!res.prospect.can_message;
          if(res.prospect.can_message_reason!=null) row.can_message_reason=res.prospect.can_message_reason||'';
          if(res.prospect.ig_ready_wait) row.ig_ready_wait=res.prospect.ig_ready_wait;
        }
      }
      const wait=res&&res.ig_ready_wait;
      const ch=((row&&row.outreach_channel)||(res&&res.outreach_channel)||'').toLowerCase();
      const q=getIgOutreachQuota();
      const lined=row?leadIsLinedUpWaiting(row):(wait&&wait.applies&&wait.unlocked===false);
      setContactQueueTab(lined?'lined_up':'ready');
      await loadContactQueue({keepTab:true, force:true});
      refreshPipelineAfterQueueMove();
      if(lined){
        toast(wait&&wait.reason?`Lined up — ${wait.reason}`:'Lined up — waiting for unlock before send');
      }else if(ch==='instagram' && q.remaining<=0){
        toast('Ready to contact — IG daily soft DM cap hit; messaging unlocks when the daily quota resets');
      }else{
        toast('Ready to contact — send from here');
      }
    }catch(e){ toast(e.message||'Could not move to Ready',true); }
  }));
  list.querySelectorAll('[data-cq-demote]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    try{
      const id=btn.dataset.cqDemote;
      const res=await api('/api/sales/prospects/'+id+'/demote-to-contact',{method:'POST',body:{}});
      const row=state.contactQueueLeads.find(x=>String(x.id)===String(id));
      if(row && res && res.prospect) patchQueueLeadStage(row, res.prospect);
      await refreshContactQueueStay();
      refreshPipelineAfterQueueMove();
      toast('Demoted to To contact');
    }catch(e){ toast(e.message,true); }
  }));
  list.querySelectorAll('[data-cq-booking]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    try{
      const on=btn.dataset.bookingOn==='1';
      const id=btn.dataset.cqBooking;
      const before=state.contactQueueLeads.find(x=>String(x.id)===String(id));
      await markBookingIds([id], on);
      if(on){
        await refreshContactQueueStay();
        toast('Marked Has booking');
      }else{
        await loadContactQueue({keepTab:true, force:true});
        renderContactQueueList();
        const back=isFreshDiscoverLead({
          ...(before||{}),
          current_booking_software:'',
          has_booking:false,
          marked_for_contact:false,
        });
        toast(back?'Cleared booking — back in Discover':'Cleared booking flag');
        if(back && typeof B.reloadDiscover==='function') B.reloadDiscover().catch(()=>{});
      }
    }catch(e){ toast(e.message,true); }
  }));
  list.querySelectorAll('[data-cq-cannot]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    await promptCannotContact(btn.dataset.cqCannot);
  }));
  list.querySelectorAll('[data-cq-clear-cannot]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    const ok=await uiConfirm({
      title:'Back to To contact?',
      message:'Clears can\'t-contact and returns this lead to To contact.',
      confirmLabel:'Move back',
    });
    if(!ok) return;
    try{
      const updated=await clearCannotContact(btn.dataset.cqClearCannot, true);
      const row=state.contactQueueLeads.find(x=>String(x.id)===String(btn.dataset.cqClearCannot));
      if(row && updated) Object.assign(row, updated);
      await loadContactQueue({keepTab:true, force:true});
      toast('Moved back to To contact');
    }catch(e){ toast(e.message,true); }
  }));
  list.querySelectorAll('[data-cq-already-connected]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    await promptAlreadyConnected(btn.dataset.cqAlreadyConnected);
  }));
  list.querySelectorAll('[data-cq-clear-connected]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    const ok=await uiConfirm({
      title:'Back to To contact?',
      message:'Clears already-connected and returns this lead to To contact.',
      confirmLabel:'Move back',
    });
    if(!ok) return;
    try{
      const updated=await clearAlreadyConnected(btn.dataset.cqClearConnected, true);
      const row=state.contactQueueLeads.find(x=>String(x.id)===String(btn.dataset.cqClearConnected));
      if(row && updated) Object.assign(row, updated);
      await refreshContactQueueStay();
      toast('Moved back to To contact');
    }catch(e){ toast(e.message,true); }
  }));
  list.querySelectorAll('[data-cq-ig-hold]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    const id=btn.dataset.cqIgHold;
    const awaiting=btn.dataset.awaiting==='1';
    try{
      const res=await setIgAwaitingFollowBack(id, awaiting);
      const row=state.contactQueueLeads.find(x=>String(x.id)===String(id));
      if(row){
        row.ig_awaiting_follow_back=!!(res&&res.ig_awaiting_follow_back);
        if(res&&res.can_message!=null) row.can_message=!!res.can_message;
        if(res&&res.can_message_reason!=null) row.can_message_reason=res.can_message_reason||'';
        if(res&&res.ig_ready_wait) row.ig_ready_wait=res.ig_ready_wait;
      }
      renderContactQueueList();
      toast(awaiting?'Held — awaiting IG follow-back':'Follow-back hold cleared');
    }catch(e){ toast(e.message,true); }
  }));
  list.querySelectorAll('[data-cq-engaged]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    const id=btn.dataset.cqEngaged;
    try{
      const form=await uiForm({
        title:'Mark Engaged',
        message:'Use when they reply or show real interest. Saves their response and moves the lead to the Engaged tab.',
        confirmLabel:'Engaged',
        fields:[
          {name:'customer_response',label:'Customer response',type:'textarea',required:true,rows:3,placeholder:'What they said / replied…'},
          {name:'note',label:'Internal note (optional)',type:'text'},
        ],
      });
      if(!form) return;
      await markEngaged(id, {
        note: form.note||'',
        customer_response: form.customer_response||'',
      });
      setContactQueueTab('engaged');
      await loadContactQueue({keepTab:true, force:true});
      refreshPipelineAfterQueueMove();
      toast('Marked Engaged — moved to Engaged tab');
    }catch(e){ toast(e.message,true); }
  }));
  list.querySelectorAll('[data-cq-lost]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    const id=btn.dataset.cqLost;
    try{
      const form=await uiForm({
        title:'Mark Lost',
        message:'No reply after +7 follow-up. Moves the lead to Lost on the pipeline.',
        confirmLabel:'Lost',
        fields:[
          {name:'lost_reason',label:'Lost reason',type:'textarea',required:true,rows:2,placeholder:'No reply after outreach ladder…'},
          {name:'note',label:'Internal note (optional)',type:'text'},
        ],
      });
      if(!form) return;
      await markLost(id, {
        lost_reason: form.lost_reason||'',
        note: form.note||'',
      });
      await loadContactQueue({keepTab:true, force:true});
      refreshPipelineAfterQueueMove();
      toast('Marked Lost');
    }catch(e){ toast(e.message,true); }
  }));
  list.querySelectorAll('[data-cq-ig-discover]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    const id=btn.dataset.cqIgDiscover;
    btn.disabled=true;
    btn.textContent='Finding IG…';
    try{
      const res=await discoverInstagram(id, { force:true });
      if(res.found && res.instagram){
        const row=state.contactQueueLeads.find(x=>String(x.id)===String(id));
        if(row){
          applyDiscoveredIg(row, res.instagram);
          // Match manual Add IG: put lead on IG process so warm / Open IG unlock.
          try{
            const updated=await api('/api/businesses/'+id,{method:'PATCH',body:{outreach_channel:'instagram'}});
            if(updated) syncQueueLeadFromBusiness(row, updated);
            else row.outreach_channel='instagram';
          }catch(_){
            row.outreach_channel='instagram';
          }
        }
        toast('Instagram found — IG channel on');
        renderContactQueueList();
        return;
      }
      toast('No Instagram link on website — paste URL in Add IG', true);
      btn.textContent='No IG';
    }catch(e){
      toast(e.message||'IG discover failed', true);
      btn.disabled=false;
      btn.textContent='Find IG';
    }
  }));
  list.querySelectorAll('[data-cq-add-ig]').forEach(btn=>btn.addEventListener('click',async ev=>{
    ev.stopPropagation();
    const id=btn.dataset.cqAddIg;
    try{
      if(typeof B.openProspectById==='function'){
        await B.openProspectById(id, { tab:'contacts', focus:'drawerInstagram' });
      }else{
        toast('Open Contacts to add Instagram URL', true);
      }
    }catch(e){ toast(e.message||'Could not open Contacts', true); }
  }));
  list.querySelectorAll('article.queue-lead').forEach(row=>row.addEventListener('click',ev=>{
    if(ev.target.closest('button,a,input,label,.actions,.checkcol')) return;
    const url=(row.dataset.maps||'').trim();
    if(url) window.open(url,'_blank','noopener');
    else toast('No map location for this lead',true);
  }));
}

export async function markContactQueueIds(ids, marked){
  const list=(ids||[]).map(Number).filter(Boolean);
  if(!list.length) return;
  // Sales prefix so mobile + web share one mark-for-contact contract.
  const res=await bulkMarkForContact(list, !!marked);
  invalidateListCache('all');
  const byId=new Map((res&&res.prospects||[]).map(p=>[Number(p.id), p]));
  list.forEach(id=>{
    const row=state.contactQueueLeads.find(x=>Number(x.id)===Number(id));
    const prospect=byId.get(Number(id));
    if(row){
      if(prospect) patchQueueLeadStage(row, prospect);
      row.marked_for_contact=!!marked;
      if(!marked) row.ready_for_contact=false;
    }
    contactQueuePick.delete(String(id));
  });
}

export async function markBookingIds(ids, hasBooking){
  const list=(ids||[]).map(Number).filter(Boolean);
  if(!list.length) return;
  const value=hasBooking?'Has booking':'';
  for(const id of list){
    // Server clears marked/ready when booking is set so lead leaves To contact / Ready.
    await api('/api/sales/prospects/'+id,{method:'PATCH',body:{current_booking_software:value}});
    const row=state.contactQueueLeads.find(x=>Number(x.id)===Number(id));
    if(row){
      row.current_booking_software=value;
      row.has_booking=!!hasBooking;
      if(hasBooking){
        row.marked_for_contact=false;
        row.ready_for_contact=false;
      }
    }
  }
  invalidateListCache('all');
}

function applyContactQueuePayload(data, country, city){
  fillContactQueueModes(data.modes||[], data.mode||'default');
  const locs=seedContactQueueLocations((data&&data.locations)||{}, country, city, (data&&data.leads)||[]);
  fillContactQueueLocationFilters(locs, country, city);
  const scope=[country,city].filter(Boolean).join(' · ');
  if($('contactQueueDef')){
    $('contactQueueDef').textContent=(data.definition||'')
      +(scope?` · Scoped to ${scope}.`:' · All countries/cities combined — pick a country then city to separate.')
      +` · All → Mark to contact → channel (+ IG warm) → Lined up → Ready → Message → Confirm sent.`;
  }
  renderContactQueueExplain(data);
  state.contactQueueLeads=data.leads||[];
  igDiscoverStarted.clear();
  const alive=new Set(state.contactQueueLeads.map(b=>String(b.id)));
  [...contactQueuePick].forEach(id=>{ if(!alive.has(id)) contactQueuePick.delete(id); });
  if($('contactQueueSearch') && contactQueueQuery && $('contactQueueSearch').value!==contactQueueQuery){
    $('contactQueueSearch').value=contactQueueQuery;
  }
  if(pagerState['contactQueue:'+state.contactQueueTab]) pagerState['contactQueue:'+state.contactQueueTab].page=1;
  syncContactQueueSearchUi();
  renderContactQueueList();
}

export async function loadContactQueue(opts={}){
  if(!opts.keepTab){ /* preserve tab when refreshing after mark */ }
  const force=!!opts.force;
  const mode=($('contactQueueMode')&&$('contactQueueMode').value)||'';
  let country=($('contactQueueCountry')&&$('contactQueueCountry').value)||'';
  let city=($('contactQueueCity')&&$('contactQueueCity').value)||'';
  if(pendingCqGeo){
    country=pendingCqGeo.country||'';
    city=pendingCqGeo.city||'';
  }
  const myGen=++cqLoadGen;
  const cacheKey=`cq:STANDALONE:${mode||'default'}:${country}:${city}`;
  const metaParams={product_line:'STANDALONE'};
  if(mode) metaParams.mode=mode;
  if(country) metaParams.country=country;
  if(city) metaParams.city=city;

  const list=$('contactQueueList');
  const pagerHost=list&&ensurePagerHost(list,'contactQueuePager');

  const result=await refreshIfChanged({
    key:cacheKey,
    metaUrl:'/api/sales/contact-queue/meta',
    metaParams,
    force,
    fullFetch:async ()=>{
      if(list){
        list.innerHTML=listSkeletonHtml({rows:5, label:'Loading contact queue…'});
        if(pagerHost) pagerHost.innerHTML='';
      }
      const qs=new URLSearchParams({product_line:'STANDALONE',limit:'0'});
      if(mode) qs.set('mode', mode);
      if(country) qs.set('country', country);
      if(city) qs.set('city', city);
      return api('/api/sales/contact-queue?'+qs.toString());
    },
  });

  await refreshIgOutreachQuota().catch(()=>{});
  // Drop superseded in-flight loads (geo deep-link / double refresh).
  if(myGen!==cqLoadGen) return;
  if(result.stale) return;
  // Clear pending only after this generation wins — keeps a newer nav intact.
  if(pendingCqGeo
    && pendingCqGeo.country===(country||'')
    && pendingCqGeo.city===(city||'')){
    pendingCqGeo=null;
  }
  applyContactQueuePayload(result.payload||{}, country, city);
}

export async function saveContactQueueMode(){
  const mode=($('contactQueueMode')&&$('contactQueueMode').value)||'default';
  await api('/api/sales/settings/contact_queue_mode?value='+encodeURIComponent(mode),{method:'PUT'});
  toast('Ranking mode saved');
  invalidateListCache('all');
  await loadContactQueue({keepTab:true, force:true});
}

/** v2+: To contact → IG warm queue or WA/email Ready (human still sends). */
export async function runOutreachBatchAssist(opts={}){
  const country=String(opts.country||(($('contactQueueCountry')&&$('contactQueueCountry').value)||'')).trim();
  const city=String(opts.city||(($('contactQueueCity')&&$('contactQueueCity').value)||'')).trim();
  const form=await uiForm({
    title:'Automate outreach',
    message:'Sets channel on To contact leads. Instagram stays for warm; WhatsApp/email promote to Ready. Does not send messages.',
    confirmLabel:'Run',
    fields:[
      {name:'limit', label:'Limit', type:'number', value:String(opts.limit||25), required:true},
    ],
  });
  if(!form) return null;
  const limit=Math.max(1, Math.min(100, Number(form.limit)||25));
  const btn=$('outreachBatchBtn');
  if(btn) btn.disabled=true;
  try{
    const job=await api('/api/sales/jobs',{
      method:'POST',
      body:{
        job_type:'outreach_batch',
        payload:{country, city, limit},
      },
    });
    let tick=await api('/api/jobs/'+job.id+'/tick',{method:'POST', body:{}});
    let guard=0;
    while(!tick.done && guard<50){
      guard+=1;
      tick=await api('/api/jobs/'+job.id+'/tick',{method:'POST', body:{}});
    }
    const s=tick.stats||{};
    toast(
      `Outreach: ${s.whatsapp_ready||0} WA Ready · ${s.instagram_warm||0} IG warm · ${s.email_ready||0} email · ${s.skipped||0} skipped`,
    );
    await loadContactQueue({keepTab:true, force:true});
    // Compose assist: open first Ready WA/email lead if bridge is wired.
    const ready=(state.contactQueueLeads||[]).find(b=>b.ready_for_contact && (b.outreach_channel==='whatsapp'||b.outreach_channel==='email'));
    if(ready){
      if(typeof B.openCompose==='function'){
        try{ B.openCompose(ready); }catch(_){}
      }else if(ready.outreach_channel==='whatsapp' && typeof B.openWhatsAppChat==='function'){
        try{ B.openWhatsAppChat(ready); }catch(_){}
      }
    }
    return tick;
  }catch(e){
    toast(e.message||String(e), true);
    return null;
  }finally{
    if(btn) btn.disabled=false;
  }
}

export function bindOutreachBatchButton(){
  const btn=$('outreachBatchBtn');
  if(!btn || btn.dataset.bound==='1') return;
  btn.dataset.bound='1';
  btn.addEventListener('click',()=>runOutreachBatchAssist().catch(e=>toast(e.message,true)));
}


registerPanel({ id: 'contactQueue', refresh: async () => { await loadContactQueue({force:true}); } });

