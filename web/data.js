const prefix = new URL('.', location.href);
const key = 'paperfinder:' + prefix.pathname + ':v1';
const syncKey = key + ':sync';
const browserKey = key + ':browser';
const indexedTerms = new Map();
const normalize = value => String(value ?? '').normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase();
const tokens = value => normalize(value).match(/[\p{L}\p{N}]+/gu) || [];

async function fetchJSON(path, {method = 'GET', body, signal, token} = {}) {
  const headers = {};
  const request = {method, signal, headers};
  if (token) headers.Authorization = 'Bearer ' + token;
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    request.body = JSON.stringify(body);
  }
  const response = await fetch(new URL(path, prefix), request);
  if (!response.ok) {
    let details;
    try { details = await response.json(); } catch { details = {}; }
    const error = new Error(details.error || 'Request failed (' + response.status + ').');
    error.status = response.status;
    throw error;
  }
  return response.json();
}

function values(papers, sources) {
  const saved = papers.filter(paper => paper.saved);
  const tags = [...new Set(papers.flatMap(paper => (paper.tags || []).map(tag => tag.name)))].sort();
  return {counts: {
    library: saved.length,
    reading: saved.filter(paper => paper.status === 'reading').length,
    finished: saved.filter(paper => paper.status === 'finished').length,
    liked: saved.filter(paper => paper.liked).length,
    pdfs: 0,
    catalog: papers.length,
  }, sources, tags};
}

function hasTerms(paper, terms) {
  if (!terms.length) return true;
  if (!indexedTerms.has(paper.id)) {
    indexedTerms.set(paper.id, [...new Set(tokens([
      paper.title, paper.authors, paper.venue, paper.doi, paper.abstract,
    ].join(' ')))].sort());
  }
  const words = indexedTerms.get(paper.id);
  return terms.every(term => {
    let start = 0;
    let end = words.length;
    while (start < end) {
      const middle = Math.floor((start + end) / 2);
      if (words[middle] < term) start = middle + 1;
      else end = middle;
    }
    return words[start]?.startsWith(term);
  });
}

const byCitations = (a, b) => (b.citations ?? -1) - (a.citations ?? -1);
const byNewest = (a, b) => (b.year ?? -1) - (a.year ?? -1);
const sorters = {
  citations: (a, b) => byCitations(a, b) || byNewest(a, b),
  newest: (a, b) => byNewest(a, b) || byCitations(a, b),
  oldest: (a, b) => (a.year ?? 9999) - (b.year ?? 9999) || byCitations(a, b),
  title: (a, b) => a.title.localeCompare(b.title),
  added: (a, b) => (b.added || '').localeCompare(a.added || '') || b.id - a.id,
};

function staticMatches(papers, sources, config) {
  const {scope, q, sort, source, tag, status, venue, pdf, cited} = config;
  const from = config.from || 0;
  const to = config.to || 9999;
  const terms = tokens(q).slice(0, 25);
  const chosenSource = sources.find(entry => entry.id === source);
  const stream = chosenSource?.provider === 'dblp' && chosenSource.query.match(/^stream(?:id)?:(.+):$/i)?.[1];
  return papers.filter(paper => {
    if (!['catalog', 'source'].includes(scope) && !paper.saved) return false;
    if (['reading', 'finished', 'unread'].includes(scope) && paper.status !== scope) return false;
    if (scope === 'liked' && !paper.liked) return false;
    if (scope === 'source' && !(paper.source_ids?.includes(source) || (stream && stream === paper.venue_key
      && (!chosenSource.year_from || paper.year >= chosenSource.year_from)
      && (!chosenSource.year_to || paper.year <= chosenSource.year_to)))) return false;
    return (!status || paper.status === status) && (!tag ||
      paper.tags?.some(item => normalize(item.name) === normalize(tag))) &&
      (!venue || normalize(paper.venue) === normalize(venue)) &&
      (!pdf || Boolean(paper.pdf_url)) && (!cited || (paper.citations != null && paper.citations >= Number(cited))) &&
      (!config.from && !config.to || (paper.year && paper.year >= from && paper.year <= to)) &&
      hasTerms(paper, terms);
  }).sort((a, b) => sorters[sort](a, b) || a.id - b.id);
}

function staticAdapter(snapshot) {
  let persisted;
  try { persisted = JSON.parse(localStorage.getItem(key)) || {}; } catch { persisted = {}; }
  const store = {patches: {}, local: [], sources: snapshot.sources, ...persisted};
  const all = new Map([...snapshot.papers, ...store.local].map(paper => [
    paper.id, {...paper, ...store.patches[paper.id]},
  ]));
  const sources = store.sources;
  let cachedList;
  function persist() {
    try { localStorage.setItem(key, JSON.stringify(store)); }
    catch { throw new Error('Browser storage is full or unavailable.'); }
  }
  function paper(id) {
    if (!all.has(id)) throw new Error('Paper not found.');
    return all.get(id);
  }
  function change(id, data) {
    const current = paper(id);
    const patch = {...data};
    if (patch.tags) patch.tags = patch.tags.map(name => ({name}));
    if (patch.saved && !current.saved) patch.added = new Date().toISOString();
    store.patches[id] = {...store.patches[id], ...patch};
    persist();
    all.set(id, {...current, ...patch});
    cachedList = null;
    return all.get(id);
  }
  function add(data) {
    if (!data.title?.trim()) throw new Error('Enter a title to add a paper in snapshot mode.');
    const doi = (data.doi || '').replace(/^https?:\/\/(?:dx\.)?doi\.org\/|^doi:\s*/i, '').toLowerCase();
    const existing = doi && [...all.values()].find(record => record.doi === doi);
    if (existing) return change(existing.id, {saved: true});
    const id = Math.max(0, ...all.keys()) + 1;
    const arxiv = (data.arxiv || '').replace(/^arxiv:\s*/i, '').replace(/v\d+$/i, '');
    const record = {
      ...data, id, doi, arxiv, saved: true, year: Number(data.year) || null, liked: false, status: 'unread',
      url: data.url || (doi && 'https://doi.org/' + encodeURIComponent(doi).replace('%2F', '/')) ||
        (arxiv && 'https://arxiv.org/abs/' + arxiv),
      pdf_url: data.pdf_url || (arxiv && 'https://arxiv.org/pdf/' + arxiv),
      added: new Date().toISOString(), notes: '', tags: [], related: [],
    };
    store.local.push(record);
    persist();
    all.set(id, record);
    cachedList = null;
    return record;
  }
  function source(data, id) {
    const actual = id ?? Math.max(0, ...sources.map(entry => entry.id)) + 1;
    const query = data.provider === 'dblp' && /^(conf|journals)\//.test(data.query)
      ? 'streamid:' + data.query.replace(/\/$/, '').toLowerCase() + ':' : data.query;
    const record = {...data, id: actual, query};
    if (sources.some(entry => entry.id !== actual && normalize(entry.label) === normalize(data.label))) {
      throw new Error('A source with this name already exists.');
    }
    const index = sources.findIndex(entry => entry.id === actual);
    if (index >= 0) sources[index] = record;
    else sources.push(record);
    persist();
    cachedList = null;
    return record;
  }
  return {
    overview: async () => values([...all.values()], sources),
    list: async ({page, size, ...config}) => {
      const query = JSON.stringify(config);
      if (cachedList?.query !== query) {
        cachedList = {query, matches: staticMatches([...all.values()], sources, config)};
      }
      const {matches} = cachedList;
      page = Math.min(page, Math.max(1, Math.ceil(matches.length / size)));
      return {items: matches.slice((page - 1) * size, page * size), count: matches.length, size, page};
    },
    paper: async id => paper(id), change: async (id, patch) => change(id, patch),
    add: async data => add(data), source: async (data, id) => source(data, id),
    jobs: async () => [],
  };
}

function rememberToken(storageKey, token) {
  try {
    if (token) localStorage.setItem(storageKey, token);
    else localStorage.removeItem(storageKey);
  } catch { throw new Error('Enable browser storage to keep your library.'); }
}

async function restoreToken(storageKey) {
  const token = localStorage.getItem(storageKey);
  if (!token) return null;
  try {
    await fetchJSON('api/sync', {token});
    return token;
  } catch (error) {
    if (error.status !== 401) throw error;
    if (localStorage.getItem(storageKey) === token) rememberToken(storageKey, null);
    return null;
  }
}

async function browserToken() {
  const restore = async () => {
    const saved = await restoreToken(browserKey);
    if (saved) return saved;
    const {token} = await fetchJSON('api/browser', {method: 'POST'});
    const concurrent = localStorage.getItem(browserKey);
    if (concurrent) return concurrent;
    rememberToken(browserKey, token);
    return token;
  };
  return navigator.locks ? navigator.locks.request(browserKey, restore) : restore();
}

export async function connect() {
  const runtime = await fetchJSON('runtime.json');
  if (runtime.mode === 'static') {
    const snapshot = await fetchJSON('library.json');
    return {...staticAdapter(snapshot), offline: true, static: true};
  }
  const token = await restoreToken(syncKey);
  const workspaceToken = token || await browserToken();
  const request = (url, options) => fetchJSON(url, {...options, token: workspaceToken});
  const post = (url, body = {}) => request(url, {method: 'POST', body});
  const patch = (url, body) => request(url, {method: 'PATCH', body});
  return {
    ...runtime, static: false,
    token,
    createToken: copyLibrary => post('api/sync', {copy_library: copyLibrary}),
    signIn: async value => {
      await fetchJSON('api/sync', {token: value});
      rememberToken(syncKey, value);
    },
    rememberToken: value => rememberToken(syncKey, value),
    overview: () => request('api/overview'),
    list: (config, signal) => request('api/papers?' + new URLSearchParams(Object.entries(config)
      .filter(([, value]) => value !== '' && value !== null && value !== undefined && value !== false)), {signal}),
    paper: id => request('api/papers/' + id), change: (id, data) => patch('api/papers/' + id, data),
    add: data => post('api/papers', data),
    source: (data, id) => id ? patch('api/sources/' + id, data) : post('api/sources', data),
    sync: id => post('api/sources/' + id + '/sync'),
    discover: data => post('api/discover', data),
    citations: data => post('api/citations', data),
    cache: id => post('api/papers/' + id + '/pdf'),
    jobs: () => request('api/jobs'),
    retry: id => post('api/jobs/' + id + '/retry'),
    pdf: id => new URL('api/papers/' + id + '/pdf', prefix).href,
  };
}
