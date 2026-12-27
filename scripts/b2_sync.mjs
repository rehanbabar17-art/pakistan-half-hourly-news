import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const RETENTION_MS = 72 * 60 * 60 * 1000;
const DAY_MS = 24 * 60 * 60 * 1000;
const TOPIC_RE = /^[A-Za-z0-9._-]{1,64}$/;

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

function encodeQuery(params) {
  return Object.keys(params)
    .sort()
    .map((k) => `${encodeURIComponent(k)}=${encodeURIComponent(params[k])}`)
    .join('&');
}

async function b2Fetch(cfg, method, objectPath, queryParams = {}, body = '') {
  const now = new Date();
  const amzDate = now.toISOString().replace(/[:-]|\.\d{3}/g, '');
  const dateStamp = amzDate.slice(0, 8);
  const canonicalUri = objectPath
    ? `/${encodePath(cfg.bucket)}/${encodePath(objectPath)}`
    : `/${encodePath(cfg.bucket)}`;
  const canonicalQuery = encodeQuery(queryParams);
  const payloadHash = sha256Hex(body);
  const signedHeaders = 'host;x-amz-content-sha256;x-amz-date';
  const canonicalHeaders = `host:${cfg.endpoint.host}\nx-amz-content-sha256:${payloadHash}\nx-amz-date:${amzDate}\n`;
  const canonicalRequest = [method, canonicalUri, canonicalQuery, canonicalHeaders, signedHeaders, payloadHash].join('\n');
  const scope = `${dateStamp}/${cfg.region}/s3/aws4_request`;
  const stringToSign = ['AWS4-HMAC-SHA256', amzDate, scope, sha256Hex(canonicalRequest)].join('\n');
  const kDate = hmac('AWS4' + cfg.secretAccessKey, dateStamp);
  const kRegion = hmac(kDate, cfg.region);
  const kService = hmac(kRegion, 's3');
  const kSigning = hmac(kService, 'aws4_request');
  const signature = crypto.createHmac('sha256', kSigning).update(stringToSign).digest('hex');
  const auth = `AWS4-HMAC-SHA256 Credential=${cfg.accessKeyId}/${scope}, SignedHeaders=${signedHeaders}, Signature=${signature}`;
  const url = `${cfg.endpoint.origin}${canonicalUri}${canonicalQuery ? '?' + canonicalQuery : ''}`;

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

function resolveKey(cfg, relPath) {
  const clean = relPath.replace(/^\/+/, '');
  return cfg.prefix ? `${cfg.prefix}/${clean}` : clean;
}

async function getJson(cfg, relPath) {
  const res = await b2Fetch(cfg, 'GET', resolveKey(cfg, relPath));
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`B2 GET ${relPath} failed: HTTP ${res.status}`);
  const text = await res.text();
  if (!text.trim()) return null;
  return JSON.parse(text);
}

async function putJson(cfg, relPath, data) {
  const body = JSON.stringify(data, null, 2);
  const res = await b2Fetch(cfg, 'PUT', resolveKey(cfg, relPath), {}, body);
  if (!res.ok) throw new Error(`B2 PUT ${relPath} failed: HTTP ${res.status}`);
  return Buffer.byteLength(body, 'utf8');
}

function decodeXmlEntities(str) {
  return String(str || '')
    .replace(/<!\[CDATA\[([\s\S]*?)\]\]>/g, '$1')
    .replace(/&amp;/g, '&')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&#39;|&apos;/g, "'")
    .replace(/&#x([0-9a-fA-F]+);/g, (_, hex) => String.fromCodePoint(parseInt(hex, 16)))
    .replace(/&#([0-9]+);/g, (_, dec) => String.fromCodePoint(parseInt(dec, 10)));
}

function stripHtml(str) {
  return decodeXmlEntities(str).replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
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

async function cmdDownloadState(cfg, stateName, localPath) {
  if (!stateName || !localPath) {
    throw new Error('Usage: download-state <stateName> <localPath>');
  }
  const rel = `github-state/${stateName}.json`;
  const data = await getJson(cfg, rel);
  if (data === null) {
    console.log(`B2 ${resolveKey(cfg, rel)} not found yet (starting fresh).`);
    return;
  }
  const dir = path.dirname(localPath);
  if (dir && dir !== '.') fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(localPath, JSON.stringify(data, null, 2), 'utf8');
  const count = Array.isArray(data) ? data.length : (data && typeof data === 'object' ? Object.keys(data).length : 1);
  console.log(`Downloaded B2 ${resolveKey(cfg, rel)} -> ${localPath} (${count} entries).`);
}

async function cmdUploadState(cfg, stateName, localPath) {
  if (!stateName || !localPath) {
    throw new Error('Usage: upload-state <stateName> <localPath>');
  }
  if (!fs.existsSync(localPath)) {
    console.log(`Local state file ${localPath} not present; skipping upload.`);
    return;
  }
  const raw = fs.readFileSync(localPath, 'utf8').trim();
  if (!raw) {
    console.log(`Local state file ${localPath} is empty; skipping upload.`);
    return;
  }
  const parsed = JSON.parse(raw);
  const rel = `github-state/${stateName}.json`;
  const bytes = await putJson(cfg, rel, parsed);
  const count = Array.isArray(parsed) ? parsed.length : (parsed && typeof parsed === 'object' ? Object.keys(parsed).length : 1);
  console.log(`Uploaded ${localPath} -> B2 ${resolveKey(cfg, rel)} (${count} entries, ${bytes} bytes).`);
}

async function cmdSyncNewsToDb(cfg, seenPath) {
  if (!seenPath || !fs.existsSync(seenPath)) {
    console.log(`No ${seenPath} file found; skipping db.json news sync.`);
    return;
  }
  const seen = JSON.parse(fs.readFileSync(seenPath, 'utf8'));
  if (!seen || typeof seen !== 'object') {
    console.log('seen_articles.json has unexpected shape; skipping db.json news sync.');
    return;
  }

  const cutoff = Date.now() - RETENTION_MS;
  const db = (await getJson(cfg, 'db.json')) || {};
  const storyMemory = Array.isArray(db.storyMemory) ? db.storyMemory.filter((s) => Date.parse(s?.timestamp || '') > cutoff) : [];
  const sentHashes = Array.isArray(db.sentHashes) ? db.sentHashes.filter((h) => Date.parse(h?.sentAt || '') > cutoff) : [];
  const logHistory = Array.isArray(db.logHistory) ? db.logHistory.filter((l) => Date.parse(l?.timestamp || '') > cutoff) : [];

  const storyIds = new Set(storyMemory.map((s) => s.storyId));
  const hashSet = new Set(sentHashes.map((h) => h.hash));
  const logUrlSet = new Set(logHistory.filter((l) => l.status === 'sent').map((l) => l.url));

  let addedStories = 0;
  let addedHashes = 0;
  let addedLogs = 0;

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
      addedStories++;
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
      addedHashes++;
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
      addedLogs++;
    }
  }

  // Sort chronologically and keep bounded sizes matching server.ts
  storyMemory.sort((a, b) => Date.parse(a.timestamp || '') - Date.parse(b.timestamp || ''));
  sentHashes.sort((a, b) => Date.parse(a.sentAt || '') - Date.parse(b.sentAt || ''));
  logHistory.sort((a, b) => Date.parse(a.timestamp || '') - Date.parse(b.timestamp || ''));

  const prunedOrChanged =
    addedStories > 0 ||
    addedHashes > 0 ||
    addedLogs > 0 ||
    storyMemory.length !== (db.storyMemory || []).length ||
    sentHashes.length !== (db.sentHashes || []).length ||
    logHistory.length !== (db.logHistory || []).length;

  if (!prunedOrChanged) {
    console.log(`B2 ${resolveKey(cfg, 'db.json')} already up to date (stories=${storyMemory.length}, hashes=${sentHashes.length}, logs=${logHistory.length}).`);
    return;
  }

  // Re-read fresh db.json right before writing to preserve concurrent dashboard edits
  const latestDb = (await getJson(cfg, 'db.json')) || {};
  const mergedStories = new Map((Array.isArray(latestDb.storyMemory) ? latestDb.storyMemory : []).filter((s) => Date.parse(s?.timestamp || '') > cutoff).map((s) => [s.storyId, s]));
  for (const s of storyMemory) {
    if (!mergedStories.has(s.storyId)) mergedStories.set(s.storyId, s);
  }
  const mergedHashes = new Map((Array.isArray(latestDb.sentHashes) ? latestDb.sentHashes : []).filter((h) => Date.parse(h?.sentAt || '') > cutoff).map((h) => [h.hash, h]));
  for (const h of sentHashes) {
    if (!mergedHashes.has(h.hash)) mergedHashes.set(h.hash, h);
  }
  const mergedLogs = Array.isArray(latestDb.logHistory) ? latestDb.logHistory.filter((l) => Date.parse(l?.timestamp || '') > cutoff) : [];
  const mergedLogKeys = new Set(mergedLogs.map((l) => `${l.status}:${l.url}`));
  for (const l of logHistory) {
    const k = `${l.status}:${l.url}`;
    if (!mergedLogKeys.has(k)) {
      mergedLogKeys.add(k);
      mergedLogs.push(l);
    }
  }

  latestDb.storyMemory = Array.from(mergedStories.values()).sort((a, b) => Date.parse(a.timestamp || '') - Date.parse(b.timestamp || ''));
  latestDb.sentHashes = Array.from(mergedHashes.values()).sort((a, b) => Date.parse(a.sentAt || '') - Date.parse(b.sentAt || '')).slice(-300);
  latestDb.logHistory = mergedLogs.sort((a, b) => Date.parse(a.timestamp || '') - Date.parse(b.timestamp || '')).slice(-400);

  const bytes = await putJson(cfg, 'db.json', latestDb);
  console.log(`Synced B2 ${resolveKey(cfg, 'db.json')}: +${addedStories} stories, +${addedHashes} hashes, +${addedLogs} logs (totals: ${latestDb.storyMemory.length}/${latestDb.sentHashes.length}/${latestDb.logHistory.length}, ${bytes} bytes).`);
}

async function cmdSyncCustomNews(cfg) {
  const custom = await getJson(cfg, 'custom-news.json');
  if (!custom || !Array.isArray(custom.rules) || custom.rules.length === 0) {
    console.log(`No active custom keyword rules in B2 ${resolveKey(cfg, 'custom-news.json')}.`);
    return;
  }
  const activeRules = custom.rules.filter((r) => r && r.active !== false && String(r.query || '').trim());
  if (activeRules.length === 0) {
    console.log('All custom keyword rules are paused; skipping checks.');
    return;
  }

  const db = (await getJson(cfg, 'db.json')) || {};
  const ntfyServer = String(process.env.NTFY_SERVER || db.ntfyServer || 'https://ntfy.sh').replace(/\/+$/, '');
  const cutoff = Date.now() - RETENTION_MS;

  const seenRaw = (await getJson(cfg, 'github-state/seen_custom_news.json')) || {};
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
            body: `[${m.source}]\n\n${m.title}${m.snippet ? `\n\n${m.snippet.slice(0, 300)}` : ''}`,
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

  await putJson(cfg, 'github-state/seen_custom_news.json', seen);

  if (newHistoryEntries.length > 0) {
    // Re-read latest custom-news.json so dashboard rule edits are NEVER overwritten
    const latestCustom = (await getJson(cfg, 'custom-news.json')) || { ntfyTopic: custom.ntfyTopic, rules: [], history: [] };
    const existingHistory = Array.isArray(latestCustom.history) ? latestCustom.history : [];
    latestCustom.history = [...newHistoryEntries, ...existingHistory]
      .filter((h) => Date.parse(h?.timestamp || '') > cutoff)
      .slice(0, 400);
    await putJson(cfg, 'custom-news.json', latestCustom);
  }

  console.log(`Checked ${activeRules.length} custom keyword rules: alertsSent=${alertsSent}, newHistory=${newHistoryEntries.length}.`);
}

async function listAllObjects(cfg) {
  let token = '';
  let totalBytes = 0;
  let totalObjects = 0;
  do {
    const query = { 'list-type': '2' };
    if (token) query['continuation-token'] = token;
    const res = await b2Fetch(cfg, 'GET', '', query);
    if (!res.ok) throw new Error(`B2 ListObjectsV2 failed: HTTP ${res.status}`);
    const xml = await res.text();
    for (const m of xml.matchAll(/<Size>(\d+)<\/Size>/g)) {
      totalObjects++;
      totalBytes += Number(m[1]) || 0;
    }
    const truncated = /<IsTruncated>true<\/IsTruncated>/i.test(xml);
    const nextMatch = xml.match(/<NextContinuationToken>([\s\S]*?)<\/NextContinuationToken>/i);
    token = truncated && nextMatch ? decodeXmlEntities(nextMatch[1]).trim() : '';
  } while (token);
  return { totalObjects, totalBytes };
}

async function cmdPruneAndMonitor(cfg) {
  const cutoff = Date.now() - RETENTION_MS;

  const db = await getJson(cfg, 'db.json');
  if (db) {
    const beforeStories = (db.storyMemory || []).length;
    const beforeHashes = (db.sentHashes || []).length;
    const beforeLogs = (db.logHistory || []).length;
    db.storyMemory = (db.storyMemory || []).filter((s) => Date.parse(s?.timestamp || '') > cutoff);
    db.sentHashes = (db.sentHashes || []).filter((h) => Date.parse(h?.sentAt || '') > cutoff);
    db.logHistory = (db.logHistory || []).filter((l) => Date.parse(l?.timestamp || '') > cutoff);
    if (
      db.storyMemory.length !== beforeStories ||
      db.sentHashes.length !== beforeHashes ||
      db.logHistory.length !== beforeLogs
    ) {
      const latestDb = await getJson(cfg, 'db.json');
      if (latestDb) {
        latestDb.storyMemory = (latestDb.storyMemory || []).filter((s) => Date.parse(s?.timestamp || '') > cutoff);
        latestDb.sentHashes = (latestDb.sentHashes || []).filter((h) => Date.parse(h?.sentAt || '') > cutoff);
        latestDb.logHistory = (latestDb.logHistory || []).filter((l) => Date.parse(l?.timestamp || '') > cutoff);
        await putJson(cfg, 'db.json', latestDb);
      }
      console.log(`Pruned expired entries from ${resolveKey(cfg, 'db.json')}.`);
    } else {
      console.log(`Read ${resolveKey(cfg, 'db.json')} OK: feeds=${(db.rssFeeds || []).length}, stories=${db.storyMemory.length}, logs=${db.logHistory.length}`);
    }
  } else {
    console.log(`${resolveKey(cfg, 'db.json')} not found yet.`);
  }

  const custom = await getJson(cfg, 'custom-news.json');
  if (custom) {
    const beforeHistory = (custom.history || []).length;
    const nextHistory = (custom.history || []).filter((h) => Date.parse(h?.timestamp || '') > cutoff);
    if (nextHistory.length !== beforeHistory) {
      const latestCustom = await getJson(cfg, 'custom-news.json');
      if (latestCustom) {
        latestCustom.history = (latestCustom.history || []).filter((h) => Date.parse(h?.timestamp || '') > cutoff);
        await putJson(cfg, 'custom-news.json', latestCustom);
        console.log(`Pruned expired history from ${resolveKey(cfg, 'custom-news.json')} (rules untouched: ${(latestCustom.rules || []).length}).`);
      }
    } else {
      console.log(`Read ${resolveKey(cfg, 'custom-news.json')} OK: rules=${(custom.rules || []).length}, history=${nextHistory.length}`);
    }
  } else {
    console.log(`${resolveKey(cfg, 'custom-news.json')} not found yet.`);
  }

  const { totalObjects, totalBytes } = await listAllObjects(cfg);
  const thresholdMb = (db && Number(db.storageAlertThresholdMb)) || 500;
  console.log(`B2 bucket=${cfg.bucket} objects=${totalObjects} totalBytes=${totalBytes} thresholdMb=${thresholdMb}`);

  const lastAlert = (db && Number(db.storageAlert500MbSentAtMs)) || 0;
  if (
    totalBytes >= thresholdMb * 1024 * 1024 &&
    Date.now() - lastAlert >= DAY_MS &&
    db &&
    TOPIC_RE.test(String(db.ntfyTopic || ''))
  ) {
    const ntfyServer = String(db.ntfyServer || 'https://ntfy.sh').replace(/\/+$/, '');
    const usedMb = (totalBytes / (1024 * 1024)).toFixed(2);
    const res = await fetch(`${ntfyServer}/${db.ntfyTopic}`, {
      method: 'POST',
      headers: {
        Title: sanitizeHeader(`Backblaze B2 Storage Alert: ${usedMb} MB / ${thresholdMb} MB`),
        Priority: '5',
        Tags: 'warning,floppy_disk',
      },
      body: `Backblaze B2 bucket "${cfg.bucket}" reached ${usedMb} MB (Alert threshold: ${thresholdMb} MB).`,
    });
    if (res.ok) {
      const latestDb = await getJson(cfg, 'db.json');
      if (latestDb) {
        latestDb.storageAlert500MbSentAtMs = Date.now();
        await putJson(cfg, 'db.json', latestDb);
      }
    }
  }
}

async function main() {
  const [cmd, arg1, arg2] = process.argv.slice(2);
  const cfg = getConfig();
  if (cmd === 'download-state') return cmdDownloadState(cfg, arg1, arg2);
  if (cmd === 'upload-state') return cmdUploadState(cfg, arg1, arg2);
  if (cmd === 'sync-news-to-db') return cmdSyncNewsToDb(cfg, arg1);
  if (cmd === 'sync-custom-news') return cmdSyncCustomNews(cfg);
  if (cmd === 'prune-and-monitor') return cmdPruneAndMonitor(cfg);
  throw new Error(`Unknown command: ${cmd || '(none)'}`);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
