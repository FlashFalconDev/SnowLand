import { Buffer } from "node:buffer";
import { createHmac, timingSafeEqual } from "node:crypto";

const MAX_BODY_BYTES = 1024 * 1024;
const MAX_MEDIA_BYTES = 50 * 1024 * 1024;
const DEFAULT_RELAY_BYTES = 24 * 1024;
const HARD_MAX_RELAY_BYTES = 512 * 1024;
const RECENT_LIMIT = 10;
const RECENT_TEXT_LIMIT = 2000;
const OLDER_TEXT_LIMIT = 200;
const PROFILE_TTL_SECONDS = 86400;
const PROFILE_TIMEOUT_MS = 2000;
const PROFILE_CONCURRENCY = 4;
// One budget per webhook for LINE, KV, R2 and relay calls. History reads and name lookups give way to it.
const SUBREQUEST_BUDGET = 50;
// Set aside per history partition, as list + bulk get pairs: two newest-key pages (the triggers take
// slots in the first one) and one legacy page. Further pages are read only if the budget still allows.
const HISTORY_CALLS = 6;
// The receiver keeps roughly the first 1,000 characters of the body. These bound the whole summary.
// "Chars" are JavaScript string length (UTF-16 code units), so an emoji counts at least twice.
const DEFAULT_SUMMARY_CHARS = 900;
const DEFAULT_SUMMARY_BYTES = 1800;
// Smallest budgets that always hold the headline, the omission note and the trigger line.
const MIN_SUMMARY_CHARS = 200;
const MIN_SUMMARY_BYTES = 400;
const HARD_MAX_SUMMARY = 8 * 1024;
const INDEX_TEXT_LIMIT = 20;
// Over budget, lines shrink one at a time, oldest first, in these passes.
const INDEX_SHORTER_LIMITS = [10, 0];
const INDEX_NAME_LIMIT = 6;
const INDEX_ATTACHMENTS = { image: "[圖]", video: "[影]", file: "[檔]" };
const MEDIA_TTL_SECONDS = 3600;
const HISTORY_TTL_SECONDS = 172800;
const HISTORY_LIMIT = 50;
const HISTORY_TIME_MAX = 999_999_999_999_999;
const HISTORY_TIME_WIDTH = 15;
const HISTORY_PAGE_SIZE = 100;
const MAX_HISTORY_PAGES = 20;
const TAIPEI_OFFSET_MS = 8 * 60 * 60 * 1000;
const LINE_SIGNATURE_LENGTH = 44;
const MEDIA_PATH = "/media/";
const MEDIA_TYPES = new Set(["image", "video", "file"]);
const QUOTE_PREVIEW_LIMIT = 30;
const QUOTE_PLACEHOLDERS = { image: "[圖片]", video: "[影片]", file: "[檔案]" };
const QUOTE_MISSING = "回覆（原訊息未存）";
const UNKNOWN_SENDER = "未知成員";
const graphemes = new Intl.Segmenter("und", { granularity: "grapheme" });
const decoder = new TextDecoder("utf-8", { fatal: true });

async function readBody(body, maxBytes) {
  if (!body) return Buffer.alloc(0);

  const reader = body.getReader();
  const chunks = [];
  let size = 0;

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) return Buffer.concat(chunks, size);

      size += value.byteLength;
      if (size > maxBytes) {
        void reader.cancel().catch(() => {});
        return null;
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
}

function hasValidLineSignature(signature, body, secret) {
  if (!secret || signature?.length !== LINE_SIGNATURE_LENGTH) return false;

  const expected = createHmac("sha256", secret).update(body).digest("base64");
  const receivedBytes = Buffer.from(signature);
  const expectedBytes = Buffer.from(expected);
  return receivedBytes.length === expectedBytes.length &&
    timingSafeEqual(receivedBytes, expectedBytes);
}

function positiveInteger(value, fallback) {
  const number = Number(value);
  return Number.isSafeInteger(number) && number > 0 ? number : fallback;
}

function byteBudget(setting, fallback, max) {
  return typeof setting === "string" || typeof setting === "number"
    ? Math.min(positiveInteger(setting, fallback), max)
    : fallback;
}

function unixSeconds() {
  return Math.floor(Date.now() / 1000);
}

function sanitizeId(id) {
  return id.replace(/[^A-Za-z0-9_-]/g, "_");
}

function mediaSignature(secret, key, exp) {
  return createHmac("sha256", secret).update(`media\n${key}\n${exp}`).digest("hex");
}

async function downloadMedia(url, env) {
  if (!env.RELAY_SIGNING_SECRET || !env.MEDIA_BUCKET) {
    return new Response(null, { status: 503 });
  }

  let key;
  try {
    key = decodeURIComponent(url.pathname.slice(MEDIA_PATH.length));
  } catch {
    return new Response(null, { status: 400 });
  }
  if (!key.startsWith("line-media/") || key.includes("..") || key.includes("\\")) {
    return new Response(null, { status: 400 });
  }

  const exp = url.searchParams.get("exp");
  const sig = url.searchParams.get("sig");
  if (!exp || /[^0-9]/.test(exp) || !Number.isSafeInteger(Number(exp)) ||
      unixSeconds() > Number(exp) || sig?.length !== 64 || /[^0-9a-f]/.test(sig)) {
    return new Response(null, { status: 403 });
  }
  const expected = mediaSignature(env.RELAY_SIGNING_SECRET, key, exp);
  if (!timingSafeEqual(Buffer.from(sig, "hex"), Buffer.from(expected, "hex"))) {
    return new Response(null, { status: 403 });
  }

  try {
    const object = await env.MEDIA_BUCKET.get(key);
    if (!object) return new Response(null, { status: 404 });

    return new Response(object.body, {
      headers: {
        "Content-Type": object.httpMetadata?.contentType || "application/octet-stream",
        "Content-Disposition": "attachment",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
      },
    });
  } catch {
    console.warn("Media storage read failed");
    return new Response(null, { status: 503 });
  }
}

async function storeMedia(message, groupId, taipeiDate, env) {
  const media = {
    type: message.type,
    contentType: null,
    size: null,
    duration: typeof message.duration === "number" ? message.duration : null,
    r2Key: null,
  };

  if (!env.LINE_CHANNEL_ACCESS_TOKEN) return { ...media, status: "skipped_missing_token" };
  if (!env.MEDIA_BUCKET) return { ...media, status: "skipped_no_bucket" };

  const maxBytes = positiveInteger(env.MEDIA_MAX_BYTES, MAX_MEDIA_BYTES);
  let bytes;
  try {
    const response = await fetch(
      `https://api-data.line.me/v2/bot/message/${encodeURIComponent(message.id)}/content`,
      {
        method: "GET",
        redirect: "manual",
        headers: { Authorization: `Bearer ${env.LINE_CHANNEL_ACCESS_TOKEN}` },
      },
    );
    if (!response.ok) {
      void response.body?.cancel().catch(() => {});
      return { ...media, status: "download_failed" };
    }

    media.contentType = response.headers.get("Content-Type") || "application/octet-stream";
    if (Number(response.headers.get("Content-Length")) > maxBytes) {
      void response.body?.cancel().catch(() => {});
      return { ...media, status: "skipped_too_large" };
    }

    bytes = await readBody(response.body, maxBytes);
    if (bytes === null) return { ...media, status: "skipped_too_large" };
  } catch {
    return { ...media, status: "download_failed" };
  }

  media.size = bytes.byteLength;
  const key = `line-media/${taipeiDate}/${sanitizeId(groupId)}/${sanitizeId(message.id)}`;
  try {
    await env.MEDIA_BUCKET.put(key, bytes, {
      httpMetadata: { contentType: media.contentType },
      customMetadata: { messageId: message.id, mediaType: message.type, taipeiDate },
    });
    return { ...media, r2Key: key, status: "stored" };
  } catch {
    console.warn("Media storage write failed");
    return { ...media, status: "storage_failed" };
  }
}

async function readHistoryPrefix(kv, prefix, triggerIds, budget, limit = Infinity) {
  const records = new Map();
  if (!kv) return { records, interrupted: false };

  try {
    let cursor;
    for (let page = 0; page < MAX_HISTORY_PAGES; page++) {
      // Claim the list and its bulk get together, so a listed page can always be read.
      if (!claimSubrequests(budget, 2)) break;
      const result = await kv.list({ prefix, cursor, limit: Math.min(HISTORY_PAGE_SIZE, limit - records.size) });
      if (result.keys.length === 0) {
        budget.used--;
      } else {
        const values = await kv.get(result.keys.map(({ name }) => name), "json");
        for (const { name } of result.keys) {
          const record = values.get(name);
          if (record && !triggerIds.has(record.messageId) && !records.has(record.messageId)) {
            records.set(record.messageId, record);
          }
        }
      }
      if (records.size === limit || result.list_complete) return { records, interrupted: false };
      if (!result.cursor || result.cursor === cursor) break;
      cursor = result.cursor;
    }
  } catch {
    console.warn("Chat history read failed");
  }
  return { records, interrupted: true };
}

async function readHistory(kv, keyScope, triggerIds, budget, limit) {
  const newest = await readHistoryPrefix(kv, `msgr:${keyScope}`, triggerIds, budget, limit);
  // Remove the legacy scan once every old writer has stopped for at least the 48-hour TTL.
  const legacy = await readHistoryPrefix(kv, `msg:${keyScope}`, triggerIds, budget);
  for (const [id, record] of legacy.records) {
    if (!newest.records.has(id)) newest.records.set(id, record);
  }
  return { records: newest.records, interrupted: newest.interrupted || legacy.interrupted };
}

function quotePreview(record) {
  if (typeof record.text !== "string") return QUOTE_PLACEHOLDERS[record.type] ?? `[${record.type}]`;
  const text = record.text.replace(/\s+/g, " ").trim();
  const parts = [...graphemes.segment(text)];
  if (parts.length <= QUOTE_PREVIEW_LIMIT) return text;
  return `${parts.slice(0, QUOTE_PREVIEW_LIMIT).map(({ segment }) => segment).join("")}…`;
}

// Returns the 「X 回覆 Y：…」 line for a reply record, or undefined for a non-reply.
// Older context items are not looked up, so unresolved names are omitted instead of
// repeating 「未知成員」.
function replyLine(record, recordsById, names, { omitUnknown = false } = {}) {
  const quotedId = record.quotedMessageId;
  if (typeof quotedId !== "string" || !quotedId) return;
  const quoted = recordsById.get(quotedId);
  if (!quoted) return QUOTE_MISSING;
  const preview = quotePreview(quoted);
  if (omitUnknown) {
    const sender = names.get(record.userId);
    const quotedName = names.get(quoted.userId);
    return `${sender ? `${sender} ` : ""}回覆${quotedName ? ` ${quotedName}` : ""}：${preview}`;
  }
  const nameOf = (userId) => names.get(userId) || UNKNOWN_SENDER;
  return `${nameOf(record.userId)} 回覆 ${nameOf(quoted.userId)}：${preview}`;
}

// The receiver reads only a prefix of each item, so replyLine goes right before text
// (or before taipeiTime when the record has no text).
function withReplyLine(item, line) {
  if (!line) return item;
  const anchor = Object.hasOwn(item, "text") ? "text" : "taipeiTime";
  const ordered = {};
  for (const [key, value] of Object.entries(item)) {
    if (key === anchor) ordered.replyLine = line;
    ordered[key] = value;
  }
  return ordered;
}

function contextItem(record, triggerId, origin, exp, env) {
  // quoteToken is kept in KV for later LINE replies; the relay only needs quotedMessageId.
  const { media, fileName, quoteToken, ...fields } = record;
  const taipeiTime = new Date(record.timestampMs + TAIPEI_OFFSET_MS).toISOString().slice(0, 19).replace("T", " ");
  const item = { ...fields, taipeiTime, isTrigger: record.messageId === triggerId };
  if (media) {
    const { r2Key, ...metadata } = media;
    if (fileName != null) item.fileName = fileName;
    item.media = metadata;
    if (r2Key && !env.MEDIA_BUCKET) {
      item.media.status = "skipped_no_bucket";
    } else if (r2Key && env.RELAY_SIGNING_SECRET) {
      const sig = mediaSignature(env.RELAY_SIGNING_SECRET, r2Key, exp);
      item.downloadUrl = `${origin}${MEDIA_PATH}${encodeURIComponent(r2Key)}?exp=${exp}&sig=${sig}`;
    }
  }
  return item;
}

function limitText(item, limit) {
  const { text } = item;
  if (typeof text !== "string" || text.length <= limit) return item;

  let count = 0;
  for (const { segment, index } of graphemes.segment(text)) {
    count += [...segment].length;
    if (count > limit) return { ...item, text: text.slice(0, index), textTruncated: true };
  }
  return item;
}

function claimSubrequests(budget, count) {
  if (budget.used + count > SUBREQUEST_BUDGET) return false;
  budget.used += count;
  return true;
}

// The signal belongs to the whole batch: once it aborts, no further LINE request starts.
async function readSenderName(userId, groupId, env, budget, signal) {
  try {
    if (!claimSubrequests(budget, 1)) return;
    const key = `profile:${sanitizeId(groupId)}:${sanitizeId(userId)}`;
    const cached = await env.CHAT_HISTORY.get(key, "text");
    if (signal.aborted) return;
    if (typeof cached === "string" && cached.trim()) return cached;

    // A miss needs the LINE request and the cache write.
    if (!claimSubrequests(budget, 2)) return;
    const response = await fetch(
      `https://api.line.me/v2/bot/group/${encodeURIComponent(groupId)}/member/${encodeURIComponent(userId)}`,
      {
        method: "GET",
        redirect: "manual",
        headers: { Authorization: `Bearer ${env.LINE_CHANNEL_ACCESS_TOKEN}` },
        signal,
      },
    );
    if (!response.ok) {
      void response.body?.cancel().catch(() => {});
      return;
    }
    const profile = await response.json();
    if (signal.aborted) return;
    const displayName = profile?.displayName;
    if (typeof displayName !== "string" || !displayName.trim()) return;
    await env.CHAT_HISTORY.put(key, displayName, { expirationTtl: PROFILE_TTL_SECONDS });
    return displayName;
  } catch {
    return undefined;
  }
}

// One per webhook: every batch shares the (group, user) dedupe, the abort signal and one deadline,
// which starts with the first batch. Batches run one at a time, so lookups never exceed the limit.
function senderNameLookup(env, budget) {
  const found = new Map();
  const tried = new Set();
  const controller = new AbortController();
  let timer;
  let deadline;
  let expired = false;

  return {
    // Earlier userIds are looked up first. The deadline holds even if KV or a body stalls.
    async read(userIds, groupId) {
      const keys = new Map([...new Set(userIds)]
        .filter((userId) => typeof userId === "string" && userId)
        .map((userId) => [userId, JSON.stringify([groupId, userId])]));
      if (!env.LINE_CHANNEL_ACCESS_TOKEN || !env.CHAT_HISTORY) return new Map();

      const queue = [...keys].filter(([, key]) => !tried.has(key));
      const drain = async () => {
        while (!controller.signal.aborted && queue.length > 0) {
          const [userId, key] = queue.shift();
          tried.add(key);
          const name = await readSenderName(userId, groupId, env, budget, controller.signal);
          if (name && !expired) found.set(key, name);
        }
      };
      if (queue.length > 0) {
        deadline ??= new Promise((resolve) => {
          timer = setTimeout(() => {
            controller.abort();
            resolve();
          }, PROFILE_TIMEOUT_MS);
        });
        await Promise.race([Promise.all(Array.from({ length: PROFILE_CONCURRENCY }, drain)), deadline]);
        // Freeze the names once a batch goes out on the deadline, so late results cannot rename
        // a sender for later triggers.
        expired = controller.signal.aborted;
      }
      return new Map([...keys].filter(([, key]) => found.has(key)).map(([userId, key]) => [userId, found.get(key)]));
    },
    close() {
      clearTimeout(timer);
    },
  };
}

// Quotes and backslashes become look-alikes so JSON escaping cannot inflate the body prefix.
function oneLine(value) {
  return typeof value === "string"
    ? value.replace(/[\p{Cc}\s]+/gu, " ").replaceAll('"', "”").replaceAll("\\", "＼").trim()
    : "";
}

function preview(text, limit) {
  const short = limitText({ text }, limit);
  return short.textTruncated ? `${short.text}…` : short.text;
}

// One line per message, oldest first. The last record is the trigger and is never omitted.
function messageIndex(records, triggerId, names, maxChars, maxBytes) {
  const entries = records.map((record) => {
    const { userId } = record;
    const shortId = typeof userId === "string" && userId.length > 4 ? `#${userId.slice(-4)}` : "未知";
    const sender = limitText({ text: oneLine(names.get(userId)) }, INDEX_NAME_LIMIT).text.trim() || shortId;
    const time = new Date(record.timestampMs + TAIPEI_OFFSET_MS).toISOString().slice(11, 16);
    const mark = record.messageId === triggerId ? "★" : "";
    return {
      // Attachments show the type marker only; file names may carry customer data.
      head: [`${mark}${time}`, sender, INDEX_ATTACHMENTS[record.type]].filter(Boolean).join(" "),
      content: record.type === "text" ? oneLine(record.text) : "",
    };
  });
  const size = (text) => ({ chars: text.length, bytes: Buffer.byteLength(text) });
  const fits = ({ chars, bytes }) => chars <= maxChars && bytes <= maxBytes;

  const render = ({ head, content }, limit, cut = preview) =>
    [head, limit && content ? cut(content, limit) : ""].filter(Boolean).join(" ");
  const bare = (text, limit) => limitText({ text }, limit).text;
  const lines = entries.map((entry) => render(entry, INDEX_TEXT_LIMIT));
  const total = size(lines.join("\n"));
  // Every older line drops to 10 before any line loses its text, so the most messages stay readable.
  for (const limit of INDEX_SHORTER_LIMITS) {
    for (let i = 0; i < lines.length && !fits(total); i++) {
      const before = size(lines[i]);
      let shorter = render(entries[i], limit);
      let after = size(shorter);
      // For a barely-over-limit text the ellipsis cancels the saving; cut without it then,
      // so every line reaches this limit before any line goes further.
      if (after.chars >= before.chars || after.bytes >= before.bytes) {
        shorter = render(entries[i], limit, bare);
        after = size(shorter);
      }
      total.chars += after.chars - before.chars;
      total.bytes += after.bytes - before.bytes;
      lines[i] = shorter;
    }
  }
  if (fits(total) || lines.length === 1) return lines.join("\n");

  const note = (count) => `（另有 ${count} 則更早）`;
  const sizes = lines.map((line) => size(`${line}\n`));
  const remaining = sizes.reduce((total, { chars, bytes }) =>
    ({ chars: total.chars + chars, bytes: total.bytes + bytes }), { chars: 0, bytes: 0 });
  let omitted = 0;
  const trimmed = () => {
    const head = size(note(omitted));
    return { chars: head.chars + remaining.chars, bytes: head.bytes + remaining.bytes };
  };
  do {
    remaining.chars -= sizes[omitted].chars;
    remaining.bytes -= sizes[omitted++].bytes;
  } while (omitted < lines.length - 1 && !fits(trimmed()));
  return [note(omitted), ...lines.slice(omitted)].join("\n");
}

function relayBody(buildIndex, limits, fields, recent, context, groupFields, truncatedReasons) {
  const { maxBytes, historyLimit, summaryChars, summaryBytes } = limits;
  const priority = { recent, recentCount: recent.length };
  const [trigger, ...older] = context;
  // Merging the fixed fields and metadata replaces two adjacent braces with one comma.
  const fixedBytes = Buffer.byteLength(JSON.stringify({
    ...fields,
    ...priority,
    ...groupFields,
    context: [trigger],
  })) - 1;
  const sizes = older.map((item) => Buffer.byteLength(JSON.stringify(item)) + 1);
  let olderBytes = sizes.reduce((total, size) => total + size, 0);
  const headline = (reasons) =>
    `觸發前最新 ${recent.length} 則見 recent；較舊 ${older.length} 則在 context；歷史最多取 ${historyLimit} 則` +
    (reasons.length ? `；原因：${reasons.join("、")}` : "");
  // Size the index against the longest headline, so payload eviction never changes it.
  const longest = `${headline([...truncatedReasons, "payload_limit"])}\n`;
  const index = buildIndex(summaryChars - longest.length, summaryBytes - Buffer.byteLength(longest));
  const metadata = () => ({
    summary: `${headline(truncatedReasons)}\n${index}`,
    truncated: truncatedReasons.length > 0,
    ...(truncatedReasons.length > 0 ? { truncatedReasons } : {}),
    contextCount: 1 + recent.length + older.length,
  });
  const bytes = () => fixedBytes + Buffer.byteLength(JSON.stringify(metadata())) + olderBytes;

  if (bytes() > maxBytes) truncatedReasons.push("payload_limit");
  while (older.length > 0 && bytes() > maxBytes) {
    older.pop();
    olderBytes -= sizes.pop();
  }

  const finalBytes = bytes();
  if (finalBytes > HARD_MAX_RELAY_BYTES) return null;
  if (finalBytes > maxBytes) console.warn("Relay payload exceeds preferred size limit");

  const { summary, ...details } = metadata();
  return JSON.stringify({ summary, ...fields, ...priority, ...details, ...groupFields, context: [trigger, ...older] });
}

function selectHistory(trigger, history) {
  const candidates = history.records.filter(({ messageId }) => messageId !== trigger.messageId);
  const selected = candidates.filter(({ timestampMs }) => timestampMs < trigger.timestampMs)
    .slice(0, history.limit)
    .sort((a, b) => b.timestampMs - a.timestampMs ||
      (a.messageId === b.messageId ? 0 : a.messageId < b.messageId ? -1 : 1));
  return { candidates, selected };
}

function summaryBudget(setting, fallback, min) {
  return Math.max(min, byteBudget(setting, fallback, HARD_MAX_SUMMARY));
}

async function forwardEvent(trigger, group, history, names, origin, targetUrl, env) {
  try {
    const { candidates, selected } = selectHistory(trigger, history);
    const recentRecords = selected.slice(0, RECENT_LIMIT);
    const recordsById = new Map(history.records.map((record) => [record.messageId, record]));

    const t = unixSeconds();
    const exp = t + positiveInteger(env.MEDIA_URL_TTL_SECONDS, MEDIA_TTL_SECONDS);
    const makeItem = (record, lineOptions) => withReplyLine(
      contextItem(record, trigger.messageId, origin, exp, env),
      replyLine(record, recordsById, names, lineOptions),
    );
    const triggerReplyLine = replyLine(trigger, recordsById, names);
    const recent = recentRecords.map((record) => {
      const item = makeItem(record);
      item.text ??= null;
      const senderName = names.get(record.userId);
      if (senderName) item.senderName = senderName;
      return limitText(item, RECENT_TEXT_LIMIT);
    });
    const senderName = names.get(trigger.userId);
    const triggerItem = makeItem(trigger);
    if (senderName) triggerItem.senderName = senderName;
    const context = [triggerItem, ...selected.slice(RECENT_LIMIT).map((record) =>
      limitText(makeItem(record, { omitUnknown: true }), OLDER_TEXT_LIMIT))];

    const truncatedReasons = [];
    if (history.interrupted) truncatedReasons.push("read_interrupted");
    if (candidates.length >= history.limit) truncatedReasons.push("history_limit");
    const records = [...selected].reverse().concat(trigger);
    const buildIndex = (maxChars, maxBytes) =>
      messageIndex(records, trigger.messageId, names, maxChars, maxBytes);
    const body = relayBody(buildIndex, {
      maxBytes: byteBudget(env.RELAY_MAX_PAYLOAD_BYTES, DEFAULT_RELAY_BYTES, HARD_MAX_RELAY_BYTES),
      historyLimit: history.limit,
      summaryChars: summaryBudget(env.RELAY_SUMMARY_MAX_CHARS, DEFAULT_SUMMARY_CHARS, MIN_SUMMARY_CHARS),
      summaryBytes: summaryBudget(env.RELAY_SUMMARY_MAX_BYTES, DEFAULT_SUMMARY_BYTES, MIN_SUMMARY_BYTES),
    }, {
      source: "line",
      ...(triggerReplyLine ? { replyLine: triggerReplyLine } : {}),
      text: trigger.text,
      timestamp: trigger.timestamp,
      timestampMs: trigger.timestampMs,
      messageId: trigger.messageId,
      webhookEventId: trigger.webhookEventId,
      userId: trigger.userId,
      ...(senderName ? { senderName } : {}),
    }, recent, context, {
      groupId: group.groupId,
      taipeiDate: group.taipeiDate,
      contextStart: `${group.taipeiDate}T00:00:00+08:00`,
    }, truncatedReasons);

    if (body === null) {
      console.warn("Relay payload exceeds hard size limit");
      return;
    }

    const v1 = createHmac("sha256", env.RELAY_SIGNING_SECRET)
      .update(`${t}.${body}`)
      .digest("hex");

    const response = await fetch(targetUrl, {
      method: "POST",
      redirect: "manual",
      headers: {
        "Content-Type": "application/json",
        "X-Relay-Signature": `t=${t},v1=${v1}`,
      },
      body,
    });
    if (!response.ok) console.warn("Relay returned HTTP status", response.status);
    await response.body?.cancel();
  } catch {
    console.warn("Relay delivery failed");
  }
}

async function relayEvents(rawBody, origin, env) {
  let payload;
  try {
    payload = JSON.parse(decoder.decode(rawBody));
  } catch {
    return;
  }

  if (!Array.isArray(payload?.events)) return;

  const groups = new Map();
  const budget = { used: 0 };
  for (const event of payload.events) {
    if (event?.type !== "message" || event.source?.type !== "group") continue;
    const { groupId, userId } = event.source;
    const { message, timestamp: timestampMs } = event;
    if (typeof groupId !== "string" || !groupId.trim() ||
        typeof message?.id !== "string" || !message.id.trim() ||
        typeof timestampMs !== "number") continue;

    const taipeiTime = new Date(timestampMs + TAIPEI_OFFSET_MS);
    const timestamp = new Date(timestampMs);
    if (!Number.isFinite(taipeiTime.getTime()) || !Number.isFinite(timestamp.getTime())) continue;
    const taipeiDate = taipeiTime.toISOString().split("T", 1)[0];
    if (taipeiDate.length !== 10) continue;

    const record = {
      messageId: message.id,
      webhookEventId: event.webhookEventId ?? null,
      userId: userId ?? null,
      timestamp: timestamp.toISOString(),
      timestampMs,
      type: message.type,
    };
    // These keys are added only when LINE sends them, so any new record (reply or not) may
    // carry quoteToken; older records without them are still read the same way.
    if (typeof message.quotedMessageId === "string" && message.quotedMessageId) {
      record.quotedMessageId = message.quotedMessageId;
    }
    if (typeof message.quoteToken === "string" && message.quoteToken) record.quoteToken = message.quoteToken;
    if (message.type === "text" && typeof message.text === "string") {
      record.text = message.text;
    } else if (MEDIA_TYPES.has(message.type)) {
      record.fileName = message.fileName ?? null;
      // A single webhook can contain several large media events.
      if (env.LINE_CHANNEL_ACCESS_TOKEN && env.MEDIA_BUCKET) budget.used += 2;
      record.media = await storeMedia(message, groupId, taipeiDate, env);
    } else {
      continue;
    }

    const keyScope = `${sanitizeId(groupId)}:${taipeiDate}:`;
    const timeKey = String(HISTORY_TIME_MAX - Math.max(0, Math.floor(timestampMs)))
      .padStart(HISTORY_TIME_WIDTH, "0");
    try {
      if (env.CHAT_HISTORY) budget.used++;
      await env.CHAT_HISTORY?.put(`msgr:${keyScope}${timeKey}:${sanitizeId(message.id)}`, JSON.stringify(record), {
        expirationTtl: HISTORY_TTL_SECONDS,
      });
    } catch {
      console.warn("Chat history write failed");
    }

    if (!groups.has(keyScope)) groups.set(keyScope, { groupId, taipeiDate, records: new Map(), triggers: [] });
    const group = groups.get(keyScope);
    group.records.set(record.messageId, record);
    if (record.text?.includes("工程")) group.triggers.push(record);
  }

  const triggered = [...groups].filter(([, group]) => group.triggers.length > 0);
  if (triggered.length === 0) return;
  const targetUrl = env.RELAY_TARGET_URL || env.RELAY_WEBHOOK_URL;
  if (!env.RELAY_SIGNING_SECRET || !targetUrl) {
    console.warn("Relay configuration incomplete");
    return;
  }

  const configuredLimit = env.RELAY_HISTORY_LIMIT;
  const limit = typeof configuredLimit === "string" || typeof configuredLimit === "number"
    ? positiveInteger(configuredLimit, HISTORY_LIMIT)
    : HISTORY_LIMIT;
  // Set aside the usual history reads and every relay POST before spending anything on optional names,
  // so each partition can be sent as soon as it is ready without waiting for the reads of later ones.
  for (const [, group] of triggered) budget.used += HISTORY_CALLS + group.triggers.length;
  const lookup = senderNameLookup(env, budget);
  for (const [keyScope, group] of triggered) {
    // The read claims its actual calls in place of the amount set aside, never touching later ones.
    budget.used -= HISTORY_CALLS;
    const triggerIds = new Set(group.triggers.map(({ messageId }) => messageId));
    const { records, interrupted } = await readHistory(env.CHAT_HISTORY, keyScope, triggerIds, budget, limit);
    for (const [id, record] of group.records) records.set(id, record);
    const history = {
      records: [...records.values()].sort((a, b) => b.timestampMs - a.timestampMs),
      interrupted,
      limit,
    };
    // Trigger senders first, then the senders they reply to, then the newest messages.
    const recordsById = new Map(history.records.map((record) => [record.messageId, record]));
    const quoted = group.triggers.map(({ quotedMessageId }) => recordsById.get(quotedMessageId)).filter(Boolean);
    const senders = group.triggers.concat(quoted, group.triggers
      .flatMap((trigger) => selectHistory(trigger, history).selected)
      .sort((a, b) => b.timestampMs - a.timestampMs));
    const names = await lookup.read(senders.map(({ userId }) => userId), group.groupId);
    for (const trigger of group.triggers) {
      await forwardEvent(trigger, group, history, names, origin, targetUrl, env);
    }
  }
  lookup.close();
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname.startsWith(MEDIA_PATH)) {
      return downloadMedia(url, env);
    }
    if (request.method !== "POST") {
      return new Response(null, { status: 405, headers: { Allow: "POST" } });
    }

    let rawBody;
    try {
      rawBody = await readBody(request.body, MAX_BODY_BYTES);
    } catch {
      return new Response(null, { status: 400 });
    }
    if (rawBody === null) return new Response(null, { status: 413 });

    if (!hasValidLineSignature(request.headers.get("X-Line-Signature"), rawBody, env.LINE_CHANNEL_SECRET)) {
      return new Response(null, { status: 401 });
    }

    ctx.waitUntil(Promise.resolve().then(() => relayEvents(rawBody, url.origin, env)));
    return new Response(null, { status: 200 });
  },
};
