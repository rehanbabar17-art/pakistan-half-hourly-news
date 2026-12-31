import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const RETENTION_MS = 72 * 60 * 60 * 1000;
const DAY_MS = 24 * 60 * 60 * 1000;
const TOPIC_RE = /^[A-Za-z0-9._-]{1,64}$/;
const SNAPSHOT_FILE = process.env.B2_SNAPSHOT_FILE || '/tmp/b2_db_snapshot.json';
const SNAPSHOT_HASH_FILE = `${SNAPSHOT_FILE}.sha256`;

const STATE_FILES = [
  { key: 'seen_articles', file: 'seen_articles.json' },
  { key: 'seen_f1_articles', file: 'seen_f1_articles.json' },
  { key: 'seen_telegram_war_noir', file: 'seen_telegram_war_noir.json' },
  { key: 'seen_acled_articles', file: 'seen_acled_articles.json' },
  { key: 'seen_mufap_nav', file: 'seen_mufap_nav.json' },
];

function getConfig() {
  const bucket = (process.env.B2_BUCKET || '').trim();
  const endpointRaw = (process.env.B2_ENDPOINT || '').trim();
  const region = (process.env.B2_REGION || 'us-east-005').trim() || 'us-east-005';
  const accessKeyId = (process.env.B2_KEY_ID || '').trim();
  const secretAccessKey = (process.env.B2_APPLICATION_KEY || '').trim();
  const prefix = ((process.env.B2_PREFIX || 'news-dispatcher').trim() || 'news-dispatcher').replace(/^\/+|\/+$/g, '');

  if (!bucket || !endpointRaw || !accessKeyId || !secretAccessKey) {
    throw new Error('Missing required B2_* environment variables (B2_BUCKET, B2_ENDPOINT, B2_KEY_ID, B2_APPLICATION_KEY).');
  }

  return {
    bucket,
    endpoint: new URL(endpointRaw),
    region,
    accessKeyId,
    secretAccessKey,
    prefix,
  };
}

const sha256Hex = (data) => crypto.createHash('sha256').update(data).digest('hex');
const hmac = (key, data) => crypto.createHmac('sha256', key).update(data).digest();
const encodePath = (p) => p.split('/').map(encodeURIComponent).join('/');

async function b2Fetch(cfg, method, objectPath, body = '') {
  const now = new Date();
  const amzDate = now.toISOString().replace(/[:-]|\.\d{3}/g, '');
  const dateStamp = amzDate.slice(0, 8);
  const canonicalUri = `/${encodePath(cfg.bucket)}/${encodePath(objectPath)}`;
  const payloadHash = sha256Hex(body);
  const signedHeaders = 'host;x-amz-content-sha256;x-amz-date';
  const canonicalHeaders = `host:${cfg.endpoint.host}\nx-amz-content-sha256:${payloadHash}\nx-amz-date:${amzDate}\n`;
  const canonicalRequest = [method, canonicalUri, '', canonicalHeaders, signedHeaders, payloadHash].join('\n');
  const scope = `${dateStamp}/${cfg.region}/s3/aws4_request`;
  const stringToSign = ['AWS4-HMAC-SHA256', amzDate, scope, sha256Hex(canonicalRequest)].join('\n');
  const kDate = hmac('AWS4' + cfg.secretAccessKey, dateStamp);
  const kRegion = hmac(kDate, cfg.region);
  const kService = hmac(kRegion, 's3');
  const kSigning = hmac(kService, 'aws4_request');
  const signature = crypto.createHmac('sha256', kSigning).update(stringToSign).digest('hex');
  const auth = `AWS4-HMAC-SHA256 Credential=${cfg.accessKeyId}/${scope}, SignedHeaders=${signedHeaders}, Signature=${signature}`;
  const url = `${cfg.endpoint.origin}${canonicalUri}`;

  return fetch(url, {
    method,
    headers: {
      Host: cfg.endpoint.host,
      'x-amz-date': amzDate,
      'x-amz-content-sha256': payloadHash,
      Authorization: auth,
      ...(body ? { 'Content-Type': 'application/json' } : {}),
    },
    body: method === 'PUT' ? body : undefined,
  });
}

function dbObjectKey(cfg) {
  return cfg.prefix ? `${cfg.prefix}/db.json` : 'db.json';
}

function decodeXmlEntities(str) {
  return String(str || '')
    .replace(/<!\[CDATA\[([\s\S]*?)\]\]>/g, '$1')
    .replace(/&amp;/g, '&')
    .replace(/&nbsp;|&#160;|\u00a0/gi, ' ')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&#39;|&apos;/g, "'")
    .replace(/&#x([0-9a-fA-F]+);/g, (_, hex) => String.fromCodePoint(parseInt(hex, 16)))
    .replace(/&#([0-9]+);/g, (_, dec) => String.fromCodePoint(parseInt(dec, 10)));
}

function stripHtml(str) {
  const first = decodeXmlEntities(str).replace(/<[^>]+>/g, ' ');
  return decodeXmlEntities(first).replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
}

function parseRssItems(xml, fallbackSource = 'RSS') {
  const items = [];
  for (const m of xml.matchAll(/<item\b[^>]*>([\s\S]*?)<\/item>/gi)) {
    const block = m[1];
    const tag = (name) => {
      const match = block.match(new RegExp(`<${name}(?:\\s[^>]*)?>([\\s\\S]*?)<\\/${name}>`, 'i'));
      return match ? decodeXmlEntities(match[1]).trim() : '';
    };
    const title = stripHtml(tag('title'));
    const link = tag('link').trim();
    const snippet = stripHtml(tag('description'));
    const pubDate = tag('pubDate');
    const sourceMatch = block.match(/<source(?:\s[^>]*)?>([\s\S]*?)<\/source>/i);
    const source = sourceMatch ? stripHtml(sourceMatch[1]) : fallbackSource;
    const tsMs = pubDate ? Date.parse(pubDate) : NaN;
    if (title && /^https?:\/\//i.test(link)) {
      items.push({
        title,
        link,
        snippet,
        source: source || fallbackSource,
        timestamp: Number.isFinite(tsMs) ? new Date(tsMs).toISOString() : new Date().toISOString(),
        tsMs: Number.isFinite(tsMs) ? tsMs : Date.now(),
      });
    }
  }
  return items;
}

function matchesAllKeywords(text, query) {
  const words = String(query || '')
    .toLowerCase()
    .split(/\s+/)
    .map((w) => w.replace(/[^a-z0-9\u0600-\u06ff]+/gi, '').trim())
    .filter((w) => w.length > 0);
  if (words.length === 0) return false;
  const haystack = String(text || '').toLowerCase();
  return words.every((w) => haystack.includes(w));
}

function sanitizeHeader(val) {
  return String(val || '').replace(/[\r\n]+/g, ' ').replace(/[^\x20-\x7E]/g, '').trim().slice(0, 120);
}

// 1 SINGLE B2 GET per workflow run
async function cmdPullAll(cfg) {
  const key = dbObjectKey(cfg);
  const res = await b2Fetch(cfg, 'GET', key);
  if (res.status === 404) {
    const empty = {
      storyMemory: [],
      sentHashes: [],
      logHistory: [],
      customNews: { ntfyTopic: 'CustomAlertsRehanUrgentCheck', rules: [], history: [] },
      githubState: {},
    };
    const body = JSON.stringify(empty, null, 2);
    fs.writeFileSync(SNAPSHOT_FILE, body, 'utf8');
    fs.writeFileSync(SNAPSHOT_HASH_FILE, '', 'utf8');
    console.log(`B2 GET ${key}: 404 (initialized empty snapshot locally).`);
    return;
  }
  if (!res.ok) {
    throw new Error(`B2 GET ${key} failed: HTTP ${res.status}`);
  }
  const text = await res.text();
  const db = text.trim() ? JSON.parse(text) : {};
  if (!db.githubState || typeof db.githubState !== 'object') {
    db.githubState = {};
  }
  const serialized = JSON.stringify(db, null, 2);
  fs.writeFileSync(SNAPSHOT_FILE, serialized, 'utf8');
  fs.writeFileSync(SNAPSHOT_HASH_FILE, sha256Hex(serialized), 'utf8');

  let extracted = 0;
  for (const { key: stateKey, file } of STATE_FILES) {
    const data = db.githubState[stateKey];
    if (data !== undefined && data !== null) {
      fs.writeFileSync(file, JSON.stringify(data, null, 2), 'utf8');
      extracted++;
    }
  }
  console.log(
    `B2 GET ${key} OK (1 read): stories=${(db.storyMemory || []).length}, logs=${(db.logHistory || []).length}, customRules=${(db.customNews?.rules || []).length}, extractedStates=${extracted}.`
  );
}

// 0 B2 calls — evaluates custom keyword rules locally against the snapshot
async function cmdCheckCustomNewsLocal() {
  if (!fs.existsSync(SNAPSHOT_FILE)) {
    console.log('No snapshot file found; skipping custom news check.');
    return;
  }
  const db = JSON.parse(fs.readFileSync(SNAPSHOT_FILE, 'utf8'));
  const custom = db.customNews && typeof db.customNews === 'object'
    ? db.customNews
    : { ntfyTopic: 'CustomAlertsRehanUrgentCheck', rules: [], history: [] };
  const rules = Array.isArray(custom.rules) ? custom.rules : [];
  const activeRules = rules.filter((r) => r && r.active !== false && String(r.query || '').trim());
  if (activeRules.length === 0) {
    console.log('No active custom keyword rules in snapshot (0 B2 calls).');
    return;
  }

  const ntfyServer = String(process.env.NTFY_SERVER || db.ntfyServer || 'https://ntfy.sh').replace(/\/+$/, '');
  const cutoff = Date.now() - RETENTION_MS;
  const githubState = db.githubState && typeof db.githubState === 'object' ? db.githubState : {};
  const seenRaw = githubState.seen_custom_news && typeof githubState.seen_custom_news === 'object'
    ? githubState.seen_custom_news
    : {};
  const seen = {};
  for (const [k, ts] of Object.entries(seenRaw)) {
    if (Number(ts) > cutoff) seen[k] = Number(ts);
  }

  const newHistoryEntries = [];
  let alertsSent = 0;

  for (const rule of activeRules) {
    const query = String(rule.query).trim();
    const displayName = String(rule.displayName || query).trim();
    const topic = String(rule.ntfyTopic || custom.ntfyTopic || '').trim();
    const rssUrl = `https://news.google.com/rss/search?q=${encodeURIComponent(query)}&hl=en-PK&gl=PK&ceid=PK:en`;

    let matches = [];
    try {
      const res = await fetch(rssUrl, {
        headers: { 'User-Agent': 'Mozilla/5.0 (compatible; NewsDispatcher/1.0)' },
        signal: AbortSignal.timeout(10000),
      });
      if (res.ok) {
        const xml = await res.text();
        matches = parseRssItems(xml, 'Google News PK').filter(
          (item) => item.tsMs > cutoff && matchesAllKeywords(`${item.title} ${item.snippet}`, query)
        );
      }
    } catch (err) {
      console.warn(`Custom news fetch error for "${query}": ${err.message}`);
    }

    const unseenMatches = matches.filter((m) => {
      const k = sha256Hex(`${rule.id}|${m.link}|${m.title}`);
      return !seen[k];
    });

    if (unseenMatches.length > 0 && TOPIC_RE.test(topic)) {
      const top = unseenMatches[0];
      for (const m of unseenMatches.slice(0, 3)) {
        const k = sha256Hex(`${rule.id}|${m.link}|${m.title}`);
        try {
          const ntfyRes = await fetch(`${ntfyServer}/${topic}`, {
            method: 'POST',
            headers: {
              Title: sanitizeHeader(`News: ${displayName}`),
              Click: m.link,
              Tags: 'mag,news',
              Priority: 'default',
            },
            body: `[${m.source}]\n\n${m.title}${m.snippet && m.snippet.toLowerCase() !== m.title.toLowerCase() ? `\n\n${m.snippet.slice(0, 300)}` : ''}\n\nLink: ${m.link}`,
          });
          if (ntfyRes.ok) {
            seen[k] = Date.now();
            alertsSent++;
          }
        } catch (err) {
          console.warn(`ntfy send failed for "${query}": ${err.message}`);
        }
      }
      newHistoryEntries.push({
        id: `cnh-${Date.now().toString(36)}-${crypto.randomBytes(3).toString('hex')}`,
        ruleId: rule.id,
        query,
        displayName,
        ntfyTopic: topic,
        action: 'search',
        matchesCount: unseenMatches.length,
        topTitle: top.title,
        topSource: top.source,
        topLink: top.link,
        timestamp: new Date().toISOString(),
      });
    }
  }

  githubState.seen_custom_news = seen;
  db.githubState = githubState;
  custom.history = [...newHistoryEntries, ...(Array.isArray(custom.history) ? custom.history : [])]
    .filter((h) => Date.parse(h?.timestamp || '') > cutoff)
    .slice(0, 400);
  db.customNews = custom;
  fs.writeFileSync(SNAPSHOT_FILE, JSON.stringify(db, null, 2), 'utf8');
  console.log(`Checked ${activeRules.length} custom keyword rules locally: alertsSent=${alertsSent}, newHistory=${newHistoryEntries.length} (0 B2 calls).`);
}

function mergeSeenArticlesIntoDb(db, seen, cutoff) {
  if (!seen || typeof seen !== 'object') return 0;
  const storyMemory = Array.isArray(db.storyMemory) ? db.storyMemory.filter((s) => Date.parse(s?.timestamp || '') > cutoff) : [];
  const sentHashes = Array.isArray(db.sentHashes) ? db.sentHashes.filter((h) => Date.parse(h?.sentAt || '') > cutoff) : [];
  const logHistory = Array.isArray(db.logHistory) ? db.logHistory.filter((l) => Date.parse(l?.timestamp || '') > cutoff) : [];

  const storyIds = new Set(storyMemory.map((s) => s.storyId));
  const hashSet = new Set(sentHashes.map((h) => h.hash));
  const logUrlSet = new Set(logHistory.filter((l) => l.status === 'sent').map((l) => l.url));

  let added = 0;
  for (const [key, rec] of Object.entries(seen)) {
    if (!rec || typeof rec !== 'object') continue;
    const rawTs = Number(rec.ts) || 0;
    const tsMs = rawTs > 1e12 ? rawTs : rawTs * 1000;
    if (!tsMs || tsMs <= cutoff) continue;

    const headline = String(rec.original_headline || rec.canonical_headline || '').trim();
    const url = String(rec.url || (Array.isArray(rec.urls) ? rec.urls[0] : '') || '').trim();
    if (!headline || !url) continue;

    const storyId = String(rec.story_id || key);
    const urlHash = sha256Hex(url);
    const isoTs = new Date(tsMs).toISOString();
    const sourceName = String(rec.source || 'GitHub News Fetcher');

    if (!storyIds.has(storyId)) {
      storyIds.add(storyId);
      storyMemory.push({
        storyId,
        urlHash,
        originalHeadline: headline,
        canonicalHeadline: String(rec.canonical_headline || headline),
        eventFingerprint: String(rec.event_fingerprint || ''),
        canonicalSummary: String(rec.canonical_summary || ''),
        entities: rec.entities && typeof rec.entities === 'object' ? rec.entities : { people: [], institutions: [], parties: [], locations: [] },
        keyFacts: rec.key_facts && typeof rec.key_facts === 'object' ? rec.key_facts : {},
        embedding: Array.isArray(rec.embedding) ? rec.embedding : [],
        sourceName,
        sourceUrl: url,
        timestamp: isoTs,
        storyType: rec.story_type || 'NEW STORY',
        updateCount: 0,
      });
      added++;
    }

    if (!hashSet.has(urlHash)) {
      hashSet.add(urlHash);
      sentHashes.push({
        hash: urlHash,
        title: headline,
        url,
        feedName: sourceName,
        sentAt: isoTs,
      });
    }

    if (!logUrlSet.has(url)) {
      logUrlSet.add(url);
      logHistory.push({
        timestamp: isoTs,
        title: headline,
        url,
        feedName: sourceName,
        status: 'sent',
        storyType: rec.story_type || 'NEW STORY',
        eventFingerprint: String(rec.event_fingerprint || ''),
        matchedStoryId: storyId,
        reason: 'Fetched by GitHub Actions Pakistan news monitor and synced to Backblaze B2',
      });
    }
  }

  db.storyMemory = storyMemory.sort((a, b) => Date.parse(a.timestamp || '') - Date.parse(b.timestamp || ''));
  db.sentHashes = sentHashes.sort((a, b) => Date.parse(a.sentAt || '') - Date.parse(b.sentAt || '')).slice(-300);
  db.logHistory = logHistory.sort((a, b) => Date.parse(a.timestamp || '') - Date.parse(b.timestamp || '')).slice(-400);
  return added;
}

// At most 1 SINGLE B2 PUT per workflow run (skipped if unchanged)
async function cmdPushAll(cfg) {
  if (!fs.existsSync(SNAPSHOT_FILE)) {
    throw new Error(`Snapshot file ${SNAPSHOT_FILE} missing; run pull-all first.`);
  }
  const db = JSON.parse(fs.readFileSync(SNAPSHOT_FILE, 'utf8'));
  const origHash = fs.existsSync(SNAPSHOT_HASH_FILE) ? fs.readFileSync(SNAPSHOT_HASH_FILE, 'utf8').trim() : '';
  const cutoff = Date.now() - RETENTION_MS;

  if (!db.githubState || typeof db.githubState !== 'object') {
    db.githubState = {};
  }

  let updatedStates = 0;
  for (const { key: stateKey, file } of STATE_FILES) {
    if (!fs.existsSync(file)) continue;
    const raw = fs.readFileSync(file, 'utf8').trim();
    if (!raw) continue;
    try {
      const parsed = JSON.parse(raw);
      db.githubState[stateKey] = parsed;
      updatedStates++;
    } catch {
      console.warn(`Skipping invalid JSON in ${file}`);
    }
  }

  // Merge Pakistan news fetched articles into db.json storyMemory/sentHashes/logHistory
  const addedStories = mergeSeenArticlesIntoDb(db, db.githubState.seen_articles, cutoff);

  // Prune customNews.history (never modify or delete rules!)
  if (db.customNews && typeof db.customNews === 'object') {
    db.customNews.history = (Array.isArray(db.customNews.history) ? db.customNews.history : [])
      .filter((h) => Date.parse(h?.timestamp || '') > cutoff)
      .slice(0, 400);
  }

  // Also prune seen_custom_news entries older than 72h
  if (db.githubState.seen_custom_news && typeof db.githubState.seen_custom_news === 'object') {
    const kept = {};
    for (const [k, ts] of Object.entries(db.githubState.seen_custom_news)) {
      if (Number(ts) > cutoff) kept[k] = Number(ts);
    }
    db.githubState.seen_custom_news = kept;
  }

  const nextSerialized = JSON.stringify(db, null, 2);
  const nextHash = sha256Hex(nextSerialized);
  const sizeBytes = Buffer.byteLength(nextSerialized, 'utf8');
  const thresholdMb = Number(db.storageAlertThresholdMb) || 500;
  const lastAlert = Number(db.storageAlert500MbSentAtMs) || 0;

  if (origHash && origHash === nextHash) {
    console.log(`No changes detected for ${dbObjectKey(cfg)} — SKIPPED B2 PUT (0 writes, size=${sizeBytes} bytes).`);
    return;
  }

  if (
    sizeBytes >= thresholdMb * 1024 * 1024 &&
    Date.now() - lastAlert >= DAY_MS &&
    TOPIC_RE.test(String(db.ntfyTopic || ''))
  ) {
    const ntfyServer = String(db.ntfyServer || 'https://ntfy.sh').replace(/\/+$/, '');
    const usedMb = (sizeBytes / (1024 * 1024)).toFixed(2);
    const res = await fetch(`${ntfyServer}/${db.ntfyTopic}`, {
      method: 'POST',
      headers: {
        Title: sanitizeHeader(`Backblaze B2 File Alert: ${usedMb} MB / ${thresholdMb} MB`),
        Priority: '5',
        Tags: 'warning,floppy_disk',
      },
      body: `Single B2 state file "${dbObjectKey(cfg)}" reached ${usedMb} MB (Alert threshold: ${thresholdMb} MB).`,
    });
    if (res.ok) {
      db.storageAlert500MbSentAtMs = Date.now();
    }
  }

  const finalBody = JSON.stringify(db, null, 2);
  const key = dbObjectKey(cfg);
  const putRes = await b2Fetch(cfg, 'PUT', key, finalBody);
  if (!putRes.ok) {
    throw new Error(`B2 PUT ${key} failed: HTTP ${putRes.status}`);
  }
  console.log(
    `B2 PUT ${key} OK (1 write): +${addedStories} new stories, totalStories=${(db.storyMemory || []).length}, states=${updatedStates}, size=${Buffer.byteLength(finalBody, 'utf8')} bytes.`
  );
}

async function main() {
  const [cmd] = process.argv.slice(2);
  if (cmd === 'check-custom-news-local') {
    return cmdCheckCustomNewsLocal();
  }
  const cfg = getConfig();
  if (cmd === 'pull-all') return cmdPullAll(cfg);
  if (cmd === 'push-all') return cmdPushAll(cfg);
  throw new Error(`Unknown command: ${cmd || '(none)'}`);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
