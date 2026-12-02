import {connect} from './data.js?v=2';
import {icon} from './icons.js';

const $ = id => document.getElementById(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[char]));
const num = new Intl.NumberFormat();
const format = value => value == null ? '—' : num.format(value);
const statuses = {unread: 'To read', reading: 'Reading', finished: 'Finished'};
const scopes = {
  library: ['All papers', 'library-big'], reading: ['Reading', 'book-open'],
  finished: ['Finished', 'circle-check'], liked: ['Liked', 'heart'],
  catalog: ['Local catalog', 'database'], discover: ['Discover', 'compass'],
};
const sorts = {citations: 'Most cited', newest: 'Newest first', oldest: 'Oldest first',
  title: 'Title A–Z', added: 'Recently added'};
const freshList = () => ({q: '', sort: 'citations', page: 1, size: 12, from: '', to: '',
  cited: '', venue: '', status: '', tag: '', pdf: false});
const filters = ['from', 'to', 'cited', 'venue', 'status', 'tag', 'pdf'];
const app = {
  mode: 'library', source: null, job: null, list: freshList(), detail: null,
  chosen: null, result: null, jobs: [], overview: {counts: {}, sources: [], tags: []},
  filtersOpen: false, detailRequest: 0, notes: new Map(),
  watched: new Map(), initialized: false,
};
let adapter;
let searchTimer;
let listRequest;
let jobTimer;
let toastTimer;
let saving = false;

function action(label, glyph, actionName, classes = '', extra = '') {
  return `<button type="button" class="button ${classes}" data-action="${actionName}" ${extra}>
    ${glyph ? icon(glyph, 16) : ''}<span>${label}</span></button>`;
}

function safeLink(value) {
  try {
    const url = new URL(value);
    return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password ? esc(url.href) : '';
  } catch { return ''; }
}

function statusPill(status) {
  return `<span class="status-pill status-${status}"><i></i>${statuses[status]}</span>`;
}

function toast(message, error = false) {
  const box = $('toast');
  box.textContent = message;
  box.toggleAttribute('data-error', error);
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, error ? 7200 : 3400);
}

function renderNav() {
  const render = scope => {
    const [label, glyph] = scopes[scope];
    const count = ['library', 'reading', 'finished', 'liked'].includes(scope) ? app.overview.counts[scope] : null;
    return `<button class="nav-link" data-action="navigate" data-view="${scope}"
      ${app.mode === scope ? 'aria-current="page"' : ''}>
      ${icon(glyph, 18)}<span>${label}</span>${count == null ? '' : `<small>${format(count)}</small>`}</button>`;
  };
  $('navigation').innerHTML = `<div class="nav-group"><h2>Library</h2>
      ${['library', 'reading', 'finished', 'liked'].map(render).join('')}</div>
    <div class="nav-group"><h2>Research</h2>${['discover', 'catalog'].map(render).join('')}</div>
    <div class="nav-group source-group"><div class="nav-heading"><h2>Sources</h2>
      <button class="icon-button" data-action="add-source" title="Add source" aria-label="Add source">${icon('plus', 16)}</button></div>
      ${app.overview.sources.map(source => `<button class="nav-link source-link" data-action="navigate"
          data-view="source" data-id="${source.id}" ${app.mode === 'source' && app.source === source.id ? 'aria-current="page"' : ''}>
          <i class="source-dot"></i><span>${esc(source.label)}</span></button>`).join('')}</div>`;
  $('mode').innerHTML = `<div class="mode-icon">${icon(adapter.static ? 'file-text' : adapter.offline ? 'wifi-off' : 'globe', 16)}</div>
    <div><strong>${adapter.static ? 'Library snapshot' : adapter.offline ? 'Offline mode' : 'Server workspace'}</strong>
    <small>${adapter.static ? 'Edits stay in this browser' : adapter.token ? 'Token library' : 'Browser library'}</small></div>`;
}

const activeSource = () => app.overview.sources.find(source => source.id === app.source);

const providerAvailable = provider => !adapter.offline || (provider === 'dblp' && adapter.local_dblp);
const dblpHint = () => adapter.local_dblp ?
  'Search the downloaded DBLP snapshot by stream, title, or author. Try conf/stoc.' :
  'Use a DBLP stream such as conf/stoc for a conference or enter search terms.';


function renderIntro() {
  const source = activeSource();
  const heading = {
    library: ['Paper library', 'Search your collection and pick up where you left off.'],
    reading: ['Reading', 'Return to the papers you have started.'],
    finished: ['Finished papers', 'Revisit what you have read and the notes you kept.'],
    liked: ['Liked papers', 'Keep the work you want to come back to close at hand.'],
    catalog: ['Local catalog', 'Search all locally indexed papers, including discoveries outside your library.'],
    discover: ['Discover papers', adapter.offline && adapter.local_dblp ?
      'Search the downloaded DBLP snapshot without an internet connection.' :
      'Search DBLP for computer science or Crossref for research across fields.'],
    source: [source?.label, source ? (source.provider === 'dblp' ? 'DBLP' : 'Crossref') + ' · ' + source.query : ''],
    job: ['Discovery results', 'Review the matches and save papers to your library.'],
  }[app.mode];
  $('crumb').textContent = app.mode === 'library' ? 'Library' : heading[0];
  const metrics = [['library', 'Papers in library', 'library-big', 'library'],
    ['reading', 'Currently reading', 'book-open', 'reading'],
    ['finished', 'Finished reading', 'circle-check', 'finished'],
    ['liked', 'Liked papers', 'heart', 'liked']];
  $('view-intro').innerHTML = `
    <section class="intro ${app.mode === 'library' ? '' : 'intro-small'}">
      <canvas class="hero-graphic" id="hero-graphic" aria-hidden="true"></canvas>
      <div class="intro-copy">
        <h1>${esc(heading[0])}</h1>
        <p>${esc(heading[1])}</p>
      </div>
      ${source && app.mode === 'source' ? `<div class="intro-actions">
        ${action('Edit source', 'square-pen', 'edit-source')}
        ${providerAvailable(source.provider) ? action('Sync source', 'refresh-cw', 'sync-source', 'primary') : ''}</div>` : ''}
    </section>
    ${app.mode === 'library' ? `<div class="metric-grid" aria-label="Library overview">
      ${metrics.map(([counter, label, glyph, scope]) => `<button class="metric" data-action="navigate" data-view="${scope}">
        <span class="metric-icon metric-${counter}">${icon(glyph, 19)}</span>
        <span><span class="metric-value" data-count="${counter}">${format(app.overview.counts[counter])}</span>
        <span class="metric-label">${label}</span></span></button>`).join('')}</div>` : ''}`;
  drawContours();
}

function drawContours() {
  const canvas = $('hero-graphic');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  canvas.width = 1000;
  canvas.height = 380;
  const centerX = 695;
  const centerY = 205;
  ctx.lineWidth = 1.15;
  for (let ring = 0; ring < 22; ring++) {
    const radius = 39 + ring * 14;
    ctx.beginPath();
    for (let point = 0; point <= 170; point++) {
      const t = point * Math.PI * 2 / 170;
      const r = radius * (1 + .21 * Math.sin(t * 3 + .7) + .11 * Math.cos(2 * t - ring / 8));
      const x = centerX + r * Math.cos(t) * 1.04 + r * Math.sin(t) * .27;
      const y = centerY + r * Math.sin(t) * .68 - r * Math.cos(t) * .23;
      if (point) ctx.lineTo(x, y); else ctx.moveTo(x, y);
    }
    ctx.closePath();
    ctx.strokeStyle = ring % 4 === 0 ? '#6d913d6c' : '#769a504a';
    ctx.stroke();
  }
  ctx.fillStyle = '#6f8d47';
  for (const [x, y, r] of [[875, 133, 4], [500, 101, 2.8], [648, 224, 3], [905, 277, 3.5]]) {
    ctx.beginPath(); ctx.arc(x, y, r, 0, Math.PI * 2); ctx.fill();
  }
}

function filterMarkup() {
  const list = app.list;
  const options = Object.entries(statuses).map(([key, label]) => `<option value="${key}" ${list.status === key ? 'selected' : ''}>${label}</option>`);
  return `<form id="filters-panel" class="filters-panel" aria-label="Paper filters" ${app.filtersOpen ? '' : 'hidden'}>
    <label>From year<input name="from" type="number" min="1" max="3000" placeholder="1965" value="${esc(list.from)}"></label>
    <label>To year<input name="to" type="number" min="1" max="3000" placeholder="2026" value="${esc(list.to)}"></label>
    <label>Min. citations<input name="cited" type="number" min="0" placeholder="Any" value="${esc(list.cited)}"></label>
    <label>Venue<input name="venue" placeholder="e.g. STOC" value="${esc(list.venue)}"></label>
    <label>Reading status<select name="status"><option value="">All statuses</option>${options.join('')}</select></label>
    <label>Tag<select name="tag"><option value="">All tags</option>${app.overview.tags.map(tag =>
      `<option ${list.tag === tag ? 'selected' : ''}>${esc(tag)}</option>`).join('')}</select></label>
    <label class="checkbox"><input type="checkbox" name="pdf" ${list.pdf ? 'checked' : ''}> Has a PDF</label>
    <div class="filter-actions">${action('Reset', '', 'reset-filters')}<button class="button primary">Apply</button></div>
  </form>`;
}

function renderList() {
  const list = app.list;
  const title = app.mode === 'library' ? 'All papers' : 'Papers';
  $('view-body').innerHTML = `
    <div class="collection-layout">
      <section class="collection" aria-label="Paper results">
        <div class="list-heading"><h2>${title}</h2><span id="results-count" class="results-count" aria-live="polite"></span></div>
        <div class="toolbar">
          <label class="search-field">${icon('search', 19)}<input type="search" id="paper-search" aria-label="Search papers"
            autocomplete="off" maxlength="400" placeholder="Title, author, or DOI…" value="${esc(list.q)}"><kbd>/</kbd></label>
          ${action('Filters', 'sliders-horizontal', 'toggle-filters', 'filter-button', 'id="filter-button" aria-controls="filters-panel"')}
          <label class="sort-field"><span class="sr-only">Sort papers</span>
            <select id="sort">${Object.entries(sorts).map(([value, name]) =>
              `<option value="${value}" ${list.sort === value ? 'selected' : ''}>${name}</option>`).join('')}</select>${icon('chevron-down', 14)}</label>
        </div>
        <div id="filter-container">${filterMarkup()}</div>
        <div class="paper-table">
          <div class="table-caption"><span>Paper</span><span>Citations</span><span>Status</span><span></span></div>
          <div id="paper-rows"><div class="empty">Loading papers…</div></div>
          <div id="pagination"></div>
        </div>
      </section>
      <aside class="inspector" id="inspector" aria-label="Paper details"></aside>
    </div>`;
  $('filter-button').setAttribute('aria-expanded', String(app.filtersOpen));
  $('filter-button').classList.toggle('active', filters.some(key => app.list[key]));
  $('paper-search').addEventListener('input', event => {
    clearTimeout(searchTimer);
    listRequest?.abort();
    app.list.q = event.target.value;
    app.list.page = 1;
    searchTimer = setTimeout(loadList, 120);
  });
  $('sort').addEventListener('change', event => {
    app.list.sort = event.target.value;
    app.list.page = 1;
    loadList();
  });
}

function rowMarkup(paper) {
  const title = esc(paper.title);
  const authors = esc(paper.authors || 'Author unknown');
  const label = paper.liked ? 'Unlike paper' : 'Like paper';
  return `<div class="paper-row ${paper.id === app.chosen ? 'selected' : ''}" data-paper="${paper.id}">
    <button class="paper-info" type="button" data-action="select" data-id="${paper.id}" aria-pressed="${paper.id === app.chosen}">
      <span class="paper-icon">${icon('file-text', 17)}</span>
      <span class="paper-summary"><strong title="${title}">${title}</strong><span class="paper-meta">
        <span title="${authors}">${authors}</span>${paper.venue ? `<span class="meta-venue">${esc(paper.venue)}</span>` : ''}
        ${paper.year ? `<span>${paper.year}</span>` : ''}</span></span>
    </button>
    <span class="citation" aria-label="${format(paper.citations)} citations">${format(paper.citations)}</span>
    ${statusPill(paper.status)}
    <button type="button" class="icon-button like ${paper.liked ? 'liked' : ''}" data-action="like-row" data-id="${paper.id}"
      aria-label="${label}" title="${label}" aria-pressed="${Boolean(paper.liked)}">${icon('heart', 17)}</button>
  </div>`;
}

function showRows() {
  const {items, count, size, page} = app.result;
  const pages = Math.max(1, Math.ceil(count / size));
  const hasFilters = app.list.q || filters.some(key => app.list[key]);
  $('results-count').textContent = format(count) + (count === 1 ? ' paper' : ' papers');
  $('paper-rows').innerHTML = items.length ? items.map(rowMarkup).join('') :
    `<div class="empty">${icon('search', 24)}<strong>${hasFilters ? 'No matching papers' : 'No papers here yet'}</strong>
      <span>${hasFilters ? 'Try another search or clear the filters.' : 'Add a paper or browse the local catalog.'}</span>
      ${hasFilters ? action('Clear search and filters', '', 'clear-search') : action('Browse catalog', 'database', 'catalog')}</div>`;
  $('pagination').innerHTML = count ? `<div class="pagination"><span>${format((page - 1) * size + 1)}–${format(Math.min(page * size, count))}
    of ${format(count)}</span><div class="page-actions">
    ${action('Previous', 'chevron-left', 'previous', '', page <= 1 ? 'disabled' : '')}
    <form id="page-form" class="page-jump">
      <input id="page-number" name="page" type="number" inputmode="numeric" min="1" max="${pages}" required
        value="${page}" style="--page-digits: ${String(pages).length}" aria-label="Page number" aria-describedby="page-total-description">
      <span id="page-total" aria-hidden="true">/ ${format(pages)}</span>
      <span id="page-total-description" class="sr-only">of ${format(pages)} pages</span>
      <button type="submit" class="button" aria-label="Go to page">Go</button>
    </form>
    ${action('Next', 'chevron-right', 'next', '', page >= pages ? 'disabled' : '')}</div></div>` : '';
}

async function loadList({preserve = false} = {}) {
  clearTimeout(searchTimer);
  listRequest?.abort();
  const controller = new AbortController();
  listRequest = controller;
  try {
    const data = await adapter.list({...app.list, scope: app.mode, source: app.source, job: app.job,
      pdf: app.list.pdf ? '1' : false}, controller.signal);
    if (controller.signal.aborted) return;
    app.result = data;
    app.list.page = data.page;
    const visible = data.items.some(paper => paper.id === app.chosen);
    if (!preserve && !visible) {
      app.chosen = data.items[0]?.id ?? null;
      app.detail = null;
    }
    const pageFocused = document.activeElement?.closest('#page-form');
    showRows();
    if (pageFocused) $('page-number')?.focus({preventScroll: true});
    if (!app.chosen) { renderDetail(); return; }
    if (!app.detail || app.detail.id !== app.chosen) await openPaper(app.chosen);
  } catch (error) {
    if (!controller.signal.aborted) {
      $('paper-rows').innerHTML = `<div class="empty">${esc(error.message)}</div>`;
    }
  }
}

function fileActions(paper) {
  const cached = paper.cached_pdf && adapter.pdf ? safeLink(adapter.pdf(paper.id)) : '';
  const provider = safeLink(paper.url);
  const direct = safeLink(paper.pdf_url);
  const preprint = paper.arxiv && safeLink('https://arxiv.org/abs/' + paper.arxiv);
  const external = (label, glyph, url, variant = '') => `<a target="_blank" rel="noopener noreferrer"
    class="button ${variant}" href="${url}">${icon(glyph, 16)}${label}</a>`;
  const pending = [...app.watched.values()].some(entry => entry.kind === 'pdf' && entry.paper === paper.id);
  let file = '';
  if (cached) file = external('Open PDF', 'book-open', cached, 'primary');
  else if (!adapter.offline) file = action(pending ? 'Caching PDF…' : 'Cache PDF', 'download', 'cache-pdf', 'primary', pending ? 'disabled' : '');
  else if (direct && adapter.static) file = external('Open PDF link', 'arrow-up-right', direct, 'primary');
  else file = '<span class="pdf-message">PDF unavailable offline</span>';
  return `<div class="pdf-actions">${file}${provider ? external('Source', 'arrow-up-right', provider) : ''}
    ${preprint && !paper.url?.startsWith('https://arxiv.org/') ? external('arXiv', 'arrow-up-right', preprint) : ''}
    ${!adapter.static && !cached ? `<button class="icon-button" type="button" data-action="pdf-url"
      aria-label="Set PDF URL" title="Set PDF URL">${icon('link-2', 17)}</button>` : ''}</div>`;
}

function renderDetail() {
  const host = $('inspector');
  if (!host) return;
  const paper = app.detail;
  if (!paper) {
    host.innerHTML = `<div class="detail-card detail-empty">${icon('book-open', 24)}<strong>Paper details</strong>
      <p>Choose a paper to see its metadata and reading notes.</p></div>`;
    return;
  }
  const link = safeLink(paper.doi ? 'https://doi.org/' + encodeURIComponent(paper.doi).replace('%2F', '/') : paper.url);
  const draft = app.notes.get(paper.id) ?? paper.notes ?? '';
  host.innerHTML = `<section class="detail-card">
    <div class="detail-head"><div class="detail-label">${icon('file-text', 17)}<h2>Paper details</h2></div>
      <button class="icon-button ${paper.liked ? 'liked' : ''}" type="button" data-action="like-detail" aria-pressed="${Boolean(paper.liked)}"
        aria-label="${paper.liked ? 'Unlike paper' : 'Like paper'}">${icon('heart', 18)}</button></div>
    <div class="detail-body">
      <h3>${esc(paper.title)}</h3>
      <p class="authors">${esc(paper.authors || 'Author unknown')}</p>
      <div class="detail-metadata">
        ${[paper.venue, paper.year].filter(Boolean).map(value => `<span class="meta-pill">${esc(value)}</span>`).join('')}
        ${paper.citations == null ? '' : `<span class="meta-pill" title="${esc(paper.citation_source || 'Citations')}">${format(paper.citations)} citations</span>`}
      </div>
      ${link && paper.doi ? `<a class="doi" href="${link}" target="_blank" rel="noopener noreferrer">${esc(paper.doi)}${icon('arrow-up-right', 13)}</a>` : ''}
      ${fileActions(paper)}
      ${!paper.saved ? action('Save to library', 'bookmark-plus', 'save-paper', 'save-library') : ''}
      ${paper.abstract ? `<details class="abstract"><summary>Abstract</summary><p>${esc(paper.abstract)}</p></details>` : ''}
    </div>
    <div class="detail-section">
      <label for="reading-status">Reading status</label>
      <div class="select-wrap"><select id="reading-status">${Object.entries(statuses).map(([value, label]) =>
        `<option value="${value}" ${paper.status === value ? 'selected' : ''}>${label}</option>`).join('')}</select>${icon('chevron-down', 14)}</div>
    </div>
    <form class="detail-section" id="notes-form">
      <label for="paper-notes">Notes</label><textarea id="paper-notes" maxlength="50000" rows="3"
        placeholder="What stood out in this paper?">${esc(draft)}</textarea>
      <button class="button note-save" ${draft === (paper.notes ?? '') ? 'disabled' : ''}>Save notes</button>
    </form>
    <div class="detail-section">
      <div class="section-label"><h4>Tags</h4>${action('Edit', 'tag', 'edit-tags', 'text-button')}</div>
      <div class="tags">${(paper.tags || []).map(tag => `<button class="meta-pill tag-button" type="button" data-action="filter-tag"
        data-tag="${esc(tag.name)}">${esc(tag.name)}</button>`).join('') || '<span class="muted">No tags yet</span>'}</div>
    </div>
    ${paper.related?.length ? `<div class="detail-section related"><h4>Related work</h4>
      ${paper.related.map(item => `<button type="button" data-action="select" data-id="${item.id}">
        <small>${esc(item.relation)}</small><span>${esc(item.title)}</span></button>`).join('')}</div>` : ''}
    ${paper.saved ? `<div class="detail-section">${action('Remove from library', '', 'unsave-paper', 'text-button')}</div>` : ''}
  </section>`;
}

async function openPaper(id, scroll = false) {
  const request = ++app.detailRequest;
  app.chosen = id;
  for (const row of document.querySelectorAll('[data-paper]')) {
    const selected = Number(row.dataset.paper) === id;
    row.classList.toggle('selected', selected);
    row.querySelector('.paper-info').setAttribute('aria-pressed', String(selected));
  }
  try {
    const paper = await adapter.paper(id);
    if (request !== app.detailRequest || app.chosen !== id || app.mode === 'discover') return;
    app.detail = paper;
    renderDetail();
    if (scroll && matchMedia('(max-width: 860px)').matches) {
      $('inspector').scrollIntoView({behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth'});
    }
  } catch (error) { toast(error.message, true); }
}

async function refreshOverview() {
  app.overview = await adapter.overview();
  renderNav();
  for (const node of document.querySelectorAll('[data-count]')) {
    node.textContent = format(app.overview.counts[node.dataset.count]);
  }
}

function changeView(view, id, preset = {}) {
  clearTimeout(searchTimer);
  listRequest?.abort();
  app.detailRequest++;
  app.mode = view;
  app.source = view === 'source' ? id : null;
  app.job = view === 'job' ? id : null;
  app.list = {...freshList(), ...preset};
  app.detail = null;
  app.chosen = null;
  app.result = null;
  app.filtersOpen = Boolean(preset.tag);
  $('sidebar').classList.remove('opened');
  $('menu-button').setAttribute('aria-expanded', 'false');
  renderNav();
  renderIntro();
  if (view === 'discover') renderDiscover();
  else { renderList(); renderDetail(); loadList(); }
  window.scrollTo({top: 0, behavior: 'instant'});
}

function queryGuide(id) {
  return `<div class="query-guide">
    <button class="query-guide-button" type="button" aria-label="Search query guide"
      aria-controls="${id}-guide" aria-expanded="false"><span aria-hidden="true">?</span></button>
    <div class="query-guide-panel" id="${id}-guide" hidden>
      <strong>Find a venue with DBLP</strong>
      <p>Enter the venue’s stream key in the query field.</p>
      <dl>
        <div><dt>STOC</dt><dd><code>conf/stoc</code></dd></div>
        <div><dt>FOCS</dt><dd><code>conf/focs</code></dd></div>
        <div><dt>SODA</dt><dd><code>conf/soda</code></dd></div>
        <div><dt>JACM</dt><dd><code>journals/jacm</code></dd></div>
        <div><dt>SICOMP</dt><dd><code>journals/siamcomp</code></dd></div>
      </dl>
      <p>For another venue, open its DBLP page and copy the path between <code>/db/</code> and <code>/index.html</code>.</p>
    </div>
  </div>`;
}

function setQueryGuide(button, open) {
  button.setAttribute('aria-expanded', String(open));
  $(button.getAttribute('aria-controls')).hidden = !open;
}

function bindQueryGuide(form) {
  const guide = form.querySelector('.query-guide');
  const button = guide.querySelector('button');
  const provider = form.elements.provider;
  const updateProvider = () => {
    guide.hidden = provider.value !== 'dblp';
    setQueryGuide(button, false);
  };
  provider.addEventListener('change', updateProvider);
  updateProvider();

  guide.addEventListener('pointerenter', event => {
    if (event.pointerType === 'mouse') setQueryGuide(button, true);
  });
  guide.addEventListener('pointerleave', event => {
    if (event.pointerType === 'mouse' && !button.matches(':focus-visible')) setQueryGuide(button, false);
  });
  button.addEventListener('focus', () => {
    if (button.matches(':focus-visible')) setQueryGuide(button, true);
  });
  button.addEventListener('blur', () => setQueryGuide(button, false));
  button.addEventListener('click', event => {
    setQueryGuide(button, event.pointerType === 'mouse' || button.getAttribute('aria-expanded') === 'false');
  });
}

function renderDiscover() {
  $('view-body').innerHTML = `<div class="discover-layout">
    <section class="detail-card discover-card">
      <h2>Search providers</h2>
      ${!providerAvailable('dblp') ? `<div class="notice">${icon('wifi-off', 18)}<div>
        <strong>Online search is unavailable</strong>
        <p>${adapter.static ? 'This snapshot stores edits in the current browser.' : 'The server is running in offline mode.'}
        You can search the local catalog.</p>${action('Open local catalog', 'database', 'catalog')}</div></div>` :
      `<form id="discover-form" class="stack">
        <label>Provider<select name="provider" id="discovery-provider"><option value="dblp">DBLP · ${adapter.local_dblp ? 'local snapshot' : 'computer science'}</option>
          ${adapter.offline ? '' : '<option value="crossref">Crossref · all fields</option>'}</select></label>
        <div class="query-field">
          <label>Search query<input name="query" id="discovery-query" required maxlength="350" placeholder="e.g. conf/stoc or graph matching"></label>
          ${queryGuide('discovery-query')}
        </div>
        <p class="hint" id="query-hint">${dblpHint()}</p>
        <div class="form-grid"><label>From year<input name="year_from" type="number" min="1" max="3000" placeholder="Any"></label>
          <label>To year<input name="year_to" type="number" min="1" max="3000" placeholder="Any"></label></div>
        <div class="form-grid"><label>Result limit<input name="limit" type="number" min="1" max="25000" value="500" required></label>
          <label>Min. citations<input name="cited" type="number" min="0" placeholder="Any"></label></div>
        ${adapter.offline ? '' : `<label class="checkbox"><input name="enrich" type="checkbox"
          ${adapter.local_dblp ? '' : 'checked'}> Enrich with Semantic Scholar citations</label>`}
        <label class="checkbox"><input name="save" type="checkbox"> Save matching papers to the library</label>
        <div><button class="button primary">${icon('search', 16)} Search papers</button></div>
      </form>`}
    </section>
    <section class="detail-card discover-card jobs-card"><div class="section-label"><h2>Activity</h2>
    ${adapter.offline ? '' : action('Citations', 'refresh-cw', 'citations', 'text-button')}</div>
    <div id="jobs-list"></div></section>
  </div>`;
  const form = $('discover-form');
  if (form) bindQueryGuide(form);
  renderJobs();
}

const kindNames = {discover: 'Paper search', doi: 'DOI lookup', pdf: 'PDF download', citations: 'Citation refresh'};

function jobCitations(job) {
  if (job.state === 'complete' && job.provider === 'dblp' && job.citation_requested === 0) {
    return '<p>Citation lookup skipped.</p>';
  }
  if (job.citation_failed == null || !['complete', 'failed'].includes(job.state)) return '';
  return `<dl class="job-citations" aria-label="Citation lookup results">
    <div><dt>Semantic Scholar</dt><dd>${format(job.citation_semantic_scholar)}</dd></div>
    <div><dt>Crossref</dt><dd>${format(job.citation_crossref)}</dd></div>
    <div title="Papers that received no citation count"><dt>Failed</dt><dd>${format(job.citation_failed)}</dd></div>
  </dl>`;
}


function renderJobs() {
  const host = $('jobs-list');
  if (!host) return;
  host.innerHTML = app.jobs.length ? app.jobs.map(job => `<div class="job"><div class="job-head">
      <strong>${kindNames[job.kind] || 'Job'}</strong><span class="job-state state-${job.state}">${esc(job.state)}</span></div>
    <p>${esc(job.message || 'Waiting for the previous job to finish.')}</p>${jobCitations(job)}<div class="job-actions">
      ${job.results ? action('View results', 'arrow-up-right', 'job-results', 'text-button', 'data-id="' + job.id + '"') : ''}
      ${job.state === 'failed' && providerAvailable(job.provider) ? action('Retry', 'refresh-cw', 'retry', 'text-button', 'data-id="' + job.id + '"') : ''}</div>
    </div>`).join('') : '<p class="empty-jobs muted">No activity yet.</p>';
}

async function updateJobs() {
  clearTimeout(jobTimer);
  if (!adapter || adapter.static) return;
  try {
    app.jobs = await adapter.jobs();
    renderJobs();
    for (const job of app.jobs) {
      if (!['complete', 'failed'].includes(job.state) || !app.watched.has(job.id)) continue;
      const watch = app.watched.get(job.id);
      app.watched.delete(job.id);
      if (job.state === 'failed') toast(job.message, true);
      else {
        toast(job.message);
        await refreshOverview();
        if (app.mode !== 'discover') {
          if (watch.paper === app.chosen && watch.paper) await openPaper(watch.paper);
          await loadList({preserve: true});
        }
      }
      if (job.state === 'failed' && watch.paper === app.chosen) renderDetail();
    }
  } catch (error) { if (app.mode === 'discover') toast(error.message, true); }
  jobTimer = setTimeout(updateJobs, app.watched.size || app.jobs.some(job => ['queued', 'running'].includes(job.state)) ? 1400 : 6500);
}

async function queue(promise, watch = {}) {
  const result = await promise;
  if (result.job_id) {
    app.watched.set(result.job_id, watch);
    toast('Added to activity.');
    updateJobs();
  }
  return result;
}

function showDialog(title, body, submitLabel, handler, {lock = false} = {}) {
  const dialog = $('dialog');
  dialog.innerHTML = `<form id="dialog-form" class="stack"><div class="dialog-heading">
    <h2 id="dialog-title">${title}</h2><button class="icon-button" type="button" data-action="close-dialog" aria-label="Close dialog">${icon('x', 20)}</button>
    </div>${body}<p class="field-error" id="dialog-error" role="alert" hidden></p>
    <div class="dialog-actions">${action('Cancel', '', 'close-dialog')}<button class="button primary">${submitLabel}</button></div></form>`;
  dialog.setAttribute('aria-labelledby', 'dialog-title');
  dialog.showModal();
  const form = $('dialog-form');
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const button = event.submitter;
    if (form.dataset.pending) return;
    if (button) button.disabled = true;
    if (lock) {
      form.dataset.pending = 'true';
      for (const control of form.querySelectorAll('button[type="button"]')) control.disabled = true;
    }
    try {
      if (await handler(Object.fromEntries(new FormData(form))) !== false) dialog.close();
    } catch (error) {
      $('dialog-error').textContent = error.message;
      $('dialog-error').hidden = false;
    } finally {
      if (button) button.disabled = false;
      if (lock) {
        delete form.dataset.pending;
        for (const control of form.querySelectorAll('button[type="button"]')) control.disabled = false;
      }
    }
  });
}

function checkSyncSwitch() {
  if (saving) throw new Error('Wait for the current paper to finish saving.');
  if (app.notes.size) throw new Error('Save your draft notes before switching libraries.');
}

function syncDialog() {
  if (adapter.token) {
    showDialog('Sync library', `<p class="hint">Changes are saved to this server as you work.
      Use the same token on another device to open this library.</p>
      <label>Sync token<input id="sync-secret" type="password" class="sync-token" readonly></label>
      <div class="sync-tools">${action('Show token', '', 'show-sync-token')}
        ${action('Sync now', 'refresh-cw', 'refresh-sync')}</div>`, 'Sign out', () => {
      checkSyncSwitch();
      adapter.rememberToken(null);
      location.reload();
    }, {lock: true});
    $('sync-secret').value = adapter.token;
    return;
  }
  showDialog('Sync library', `<p class="hint">Use a token to sync saved papers, notes, likes, and tags across devices.</p>
    <label>Sync token<input id="sync-secret" name="token" type="password" required maxlength="100"
      autocomplete="off" spellcheck="false" autofocus></label>
    ${action('Create a token', '', 'create-sync-token', 'text-button sync-create')}`, 'Sign in', async data => {
    checkSyncSwitch();
    await adapter.signIn(data.token.trim());
    location.reload();
  }, {lock: true});
  const field = $('sync-secret');
  field.addEventListener('input', () => { $('dialog-error').hidden = true; });
}

function createSyncDialog() {
  $('dialog').close();
  let token;
  showDialog('Create a sync token', `<div id="sync-create-content" class="stack">
    <p class="hint">You’ll use this token to open your library on other devices.</p>
    <label class="checkbox"><input type="checkbox" name="copy_library" checked> Copy this browser’s library</label>
    </div>`, 'Create token', async data => {
    checkSyncSwitch();
    if (!token) {
      ({token} = await adapter.createToken(data.copy_library === 'on'));
      $('dialog-title').textContent = 'Save your sync token';
      $('dialog-error').hidden = true;
      $('sync-create-content').innerHTML = `<p class="hint">Keep this token somewhere safe.
        Anyone with it can open and edit this library.</p>
        <label>Sync token<input id="sync-secret" class="sync-token" readonly></label>
        <div class="sync-tools">${action('Copy token', '', 'copy-sync-token')}</div>`;
      const field = $('sync-secret');
      field.value = token;
      field.focus();
      field.select();
      $('dialog-form').querySelector('.primary').textContent = 'Start syncing';
      return false;
    }
    adapter.rememberToken(token);
    location.reload();
  }, {lock: true});
}

function tagsDialog(paper) {
  const selected = new Set((paper.tags || []).map(tag => tag.name));
  const known = [...new Set([...app.overview.tags, ...selected])];
  showDialog('Edit tags', `<div id="selected-tags" class="selected-tags" role="group" aria-label="Selected tags"></div>
    ${known.length ? `<div class="tag-picker">
      <label>Existing tag<select id="existing-tag"></select></label>
      <button class="button" type="button" id="add-existing-tag" disabled>Add</button>
    </div>` : ''}
    <label>New tags<input name="tags" maxlength="3200" placeholder="Graphs, data structures"
      aria-describedby="new-tags-hint"></label>
    <p class="hint" id="new-tags-hint">Separate new tags with commas.</p>`, 'Save tags', data => {
    const newTags = data.tags.split(',').map(value => value.trim()).filter(Boolean);
    return changePaper(paper, {tags: [...new Set([...selected, ...newTags])], saved: true}, 'Tags saved.');
  });

  const chips = $('selected-tags');
  const picker = $('existing-tag');
  const add = $('add-existing-tag');
  const render = () => {
    chips.hidden = !selected.size;
    chips.innerHTML = [...selected].map((tag, index) => `<button class="meta-pill tag-button" type="button"
      data-index="${index}" aria-label="Remove tag ${esc(tag)}"><span>${esc(tag)}</span>${icon('x', 13)}</button>`).join('');
    if (picker) {
      const choice = picker.value;
      const available = known.filter(tag => !selected.has(tag));
      picker.replaceChildren(new Option(available.length ? 'Choose a tag' : 'All existing tags added', ''),
        ...available.map(tag => new Option(tag, tag)));
      if (available.includes(choice)) picker.value = choice;
      add.disabled = !picker.value;
    }
  };
  picker?.addEventListener('change', () => { add.disabled = !picker.value; });
  add?.addEventListener('click', () => {
    if (!picker.value) return;
    selected.add(picker.value);
    render();
    picker.focus();
  });
  chips.addEventListener('click', event => {
    const chip = event.target.closest('button');
    if (!chip) return;
    const index = Number(chip.dataset.index);
    selected.delete([...selected][index]);
    render();
    (chips.children[index] || chips.lastElementChild || picker).focus();
  });
  render();
}

function addDialog() {
  showDialog('Add a paper', `<label>DOI<input name="doi" maxlength="600" placeholder="10.1145/…"></label>
    <p class="hint">${adapter.static ? 'Enter a title to save the paper in this browser.' :
    adapter.offline ? 'Use a DOI already in the catalog or enter the paper details below.' :
    'Enter a DOI for a metadata lookup, or add the paper details below.'}</p>
    <label>Title<input name="title" maxlength="500" placeholder="Paper title"></label>
    <label>Authors<input name="authors" maxlength="2000" placeholder="Author names, separated by commas"></label>
    <div class="form-grid"><label>Venue<input name="venue" maxlength="250" placeholder="e.g. STOC"></label>
    <label>Year<input type="number" min="1" max="3000" name="year" placeholder="e.g. 2025"></label></div>
    <details class="more-fields"><summary>Links and arXiv</summary><label>arXiv ID<input name="arxiv" maxlength="150" placeholder="e.g. 2301.00001"></label>
    <label>Source URL<input type="url" name="url" maxlength="2000" placeholder="https://"></label>
    <label>PDF URL<input type="url" name="pdf_url" maxlength="2000" placeholder="https://"></label></details>`,
  'Add paper', async data => {
    const result = await queue(adapter.add(data), {kind: 'doi'});
    await refreshOverview();
    if (result.job_id) changeView('discover');
    else {
      changeView('library', null, {sort: 'added'});
      await openPaper(result.id);
      toast('Paper added to the library.');
    }
  });
}

function sourceDialog(source) {
  showDialog(source ? 'Edit source' : 'Add a source', `<label>Source name<input name="label" required maxlength="75"
    value="${esc(source?.label)}" placeholder="e.g. SODA"></label>
    <label>Provider<select name="provider"><option value="dblp">DBLP · computer science</option>
      <option value="crossref" ${source?.provider === 'crossref' ? 'selected' : ''}>Crossref · all fields</option></select></label>
    <div class="query-field">
      <label>Conference, journal, or query<input name="query" required maxlength="350" value="${esc(source?.query)}"
        placeholder="e.g. conf/soda"></label>
      ${queryGuide('source-query')}
    </div>
    <p class="hint">Use a DBLP stream key for proceedings or a venue name for Crossref.</p>
    <div class="form-grid"><label>From year<input type="number" name="year_from" min="1" max="3000"
      value="${esc(source?.year_from)}"></label><label>To year<input type="number" name="year_to" min="1" max="3000"
      value="${esc(source?.year_to)}"></label></div>`, 'Save source', async data => {
    const saved = await adapter.source(data, source?.id);
    await refreshOverview();
    changeView('source', saved.id);
    toast('Source saved.');
  });
  bindQueryGuide($('dialog-form'));
}

async function changePaper(paper, patch, message) {
  if (saving) return;
  saving = true;
  try {
    const changed = await adapter.change(paper.id, patch);
    if ('notes' in patch) app.notes.delete(paper.id);
    if (app.chosen === paper.id && app.mode !== 'discover') { app.detail = changed; renderDetail(); }
    await refreshOverview();
    if (app.mode !== 'discover') await loadList({preserve: true});
    if (message) toast(message);
  } catch (error) { toast(error.message, true); throw error; }
  finally { saving = false; }
}

const actions = {
  'sync-library': syncDialog,
  'create-sync-token': createSyncDialog,
  'show-sync-token': button => {
    const field = $('sync-secret');
    const reveal = field.type === 'password';
    field.type = reveal ? 'text' : 'password';
    button.querySelector('span').textContent = reveal ? 'Hide token' : 'Show token';
  },
  'copy-sync-token': async button => {
    const field = $('sync-secret');
    field.focus();
    field.select();
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(field.value);
      button.querySelector('span').textContent = 'Copied';
    }
  },
  'refresh-sync': () => {
    checkSyncSwitch();
    location.reload();
  },
  navigate: button => changeView(button.dataset.view, Number(button.dataset.id)),
  catalog: () => changeView('catalog'),
  select: button => openPaper(Number(button.dataset.id), true),
  'toggle-filters': () => {
    app.filtersOpen = !app.filtersOpen;
    $('filters-panel').hidden = !app.filtersOpen;
    $('filter-button').setAttribute('aria-expanded', String(app.filtersOpen));
  },
  'reset-filters': () => {
    for (const key of filters) app.list[key] = freshList()[key];
    app.list.page = 1;
    $('filter-container').innerHTML = filterMarkup();
    $('filter-button').classList.remove('active');
    loadList();
  },
  'clear-search': () => {
    app.list.q = '';
    $('paper-search').value = '';
    actions['reset-filters']();
  },
  next: () => {
    app.list.page = Math.min(app.list.page + 1, Math.ceil(app.result.count / app.result.size));
    loadList();
  },
  previous: () => { app.list.page = Math.max(1, app.list.page - 1); loadList(); },
  'like-row': button => {
    const paper = app.result.items.find(item => item.id === Number(button.dataset.id));
    return changePaper(paper, {liked: !paper.liked, ...(!paper.liked ? {saved: true} : {})});
  },
  'like-detail': () => changePaper(app.detail, {liked: !app.detail.liked, ...(!app.detail.liked ? {saved: true} : {})}),
  'save-paper': () => changePaper(app.detail, {saved: true}, 'Saved to the library.'),
  'unsave-paper': () => {
    const paper = app.detail;
    showDialog('Remove from library?', '<p>The paper will stay in the local catalog with its notes and reading status.</p>',
      'Remove paper', () => changePaper(paper, {saved: false}, 'Removed from the library.'));
  },
  'close-dialog': () => $('dialog').close(),
  'add-source': () => sourceDialog(),
  'edit-source': () => sourceDialog(activeSource()),
  'sync-source': async () => { await queue(adapter.sync(app.source), {kind: 'discover'}); changeView('discover'); },
  'filter-tag': button => changeView('catalog', null, {tag: button.dataset.tag}),
  'edit-tags': () => tagsDialog(app.detail),
  'pdf-url': () => {
    const paper = app.detail;
    showDialog('Set PDF URL', `<label>Direct PDF URL<input name="pdf_url" type="url" maxlength="2000"
      placeholder="https://" value="${esc(paper.pdf_url)}"></label>`, 'Save link',
    data => changePaper(paper, {pdf_url: data.pdf_url}, 'PDF link saved.'));
  },
  'cache-pdf': async () => {
    const paper = app.detail;
    const result = await queue(adapter.cache(paper.id), {kind: 'pdf', paper: paper.id});
    if (result.cached) await openPaper(paper.id);
    else renderDetail();
  },
  'job-results': button => changeView('job', Number(button.dataset.id)),
  retry: async button => { await queue(adapter.retry(Number(button.dataset.id))); },
  citations: () => showDialog('Refresh citations', `<label>Scope<select name="scope"><option value="library">
    Library</option><option value="catalog">All catalog papers</option></select></label>
    <label>Paper limit<input type="number" name="limit" min="1" max="25000" value="500" required></label>
    <label class="checkbox"><input type="checkbox" name="force"> Refresh counts already stored</label>`,
    'Refresh', data => queue(adapter.citations({...data, force: data.force === 'on'}), {kind: 'citations'})),
};

document.addEventListener('click', event => {
  const button = event.target.closest('[data-action]');
  const handler = button && actions[button.dataset.action];
  if (handler) Promise.resolve().then(() => handler(button)).catch(error => toast(error.message, true));
});

document.addEventListener('input', event => {
  if (event.target.id !== 'paper-notes' || !app.detail) return;
  if (event.target.value === (app.detail.notes ?? '')) app.notes.delete(app.detail.id);
  else app.notes.set(app.detail.id, event.target.value);
  const submit = $('notes-form').querySelector('button');
  submit.disabled = event.target.value === (app.detail.notes ?? '');
});

document.addEventListener('change', event => {
  if (event.target.id === 'reading-status') {
    changePaper(app.detail, {status: event.target.value, saved: true}, 'Reading status saved.').catch(renderDetail);
  } else if (event.target.id === 'discovery-provider') {
    const dblp = event.target.value === 'dblp';
    $('query-hint').textContent = dblp ? dblpHint() :
      'Search by title, topic, or author across research fields.';
    $('discovery-query').placeholder = dblp ? 'e.g. conf/stoc or graph matching' : 'e.g. biodiversity in rivers';
    const enrich = $('discover-form').elements.enrich;
    if (enrich) enrich.checked = dblp && !adapter.local_dblp;
  }
});

document.addEventListener('submit', event => {
  if (event.target.id === 'dialog-form') return;
  event.preventDefault();
  const form = event.target;
  const data = Object.fromEntries(new FormData(form));
  if (form.id === 'page-form') {
    app.list.page = form.elements.page.valueAsNumber;
    loadList();
  } else if (form.id === 'filters-panel') {
    if (data.from && data.to && Number(data.from) > Number(data.to)) {
      toast('The start year must be before the end year.', true);
      return;
    }
    Object.assign(app.list, {...data, pdf: data.pdf === 'on', page: 1});
    app.filtersOpen = false;
    form.hidden = true;
    $('filter-button').classList.toggle('active', filters.some(key => app.list[key]));
    $('filter-button').setAttribute('aria-expanded', 'false');
    $('filter-button').focus();
    loadList();
  } else if (form.id === 'notes-form') {
    changePaper(app.detail, {notes: $('paper-notes').value, saved: true}, 'Notes saved.').catch(() => {});
  } else if (form.id === 'discover-form') {
    queue(adapter.discover({...data, enrich: data.enrich === 'on', save: data.save === 'on'}), {kind: 'discover'})
      .catch(error => toast(error.message, true));
  }
});

function focusSearch() {
  if (app.mode === 'discover') $('discovery-query')?.focus();
  else $('paper-search')?.focus();
}

document.addEventListener('keydown', event => {
  if (event.key === 'Escape') {
    const guide = ($('dialog').open ? $('dialog') : document).querySelector('.query-guide-button[aria-expanded="true"]');
    if (guide) {
      event.preventDefault();
      setQueryGuide(guide, false);
      return;
    }
  }
  if (event.key === '/' && !$('dialog').open && !event.target.matches('input, textarea, select, [contenteditable]') && app.initialized) {
    event.preventDefault();
    focusSearch();
  }
});

$('wordmark').onclick = () => adapter && changeView('library');
$('hotkey').onclick = focusSearch;
$('add-paper').innerHTML = icon('plus', 18) + '<span>Add paper</span>';
$('add-paper').onclick = () => adapter && addDialog();
$('menu-button').innerHTML = icon('menu', 21);
$('menu-button').onclick = () => {
  $('menu-button').setAttribute('aria-expanded', String($('sidebar').classList.toggle('opened')));
};
$('dialog').addEventListener('cancel', event => {
  if ($('dialog-form')?.dataset.pending) event.preventDefault();
});

async function initialize() {
  try {
    adapter = await connect();
    await refreshOverview();
    if (adapter.token_sync) {
      const button = $('sync-button');
      button.innerHTML = icon(adapter.token ? 'check' : 'refresh-cw', 16) +
        `<span>${adapter.token ? 'Synced' : 'Sync'}</span>`;
      button.hidden = false;
    }
    changeView('library');
    app.initialized = true;
    updateJobs();
  } catch (error) {
    $('view-body').innerHTML = `<div class="empty startup-error"><h1>Library unavailable</h1><p>${esc(error.message)}</p>
      <button class="button" type="button" id="reload">Reload</button></div>`;
    $('reload').onclick = () => location.reload();
  }
}
initialize();
