// WhatsApp sender for the mention monitor.
//   node whatsapp/send.mjs link   -> link this sender to a WhatsApp account with a pairing code
//   node whatsapp/send.mjs send   -> post new items from outbox.json to the group
// Connects as a linked device (like WhatsApp Web) through the open-source Baileys library.
// This is not an official WhatsApp API.
import fs from 'node:fs'
import pino from 'pino'

const mod = await import('@whiskeysockets/baileys')
const lib = mod.useMultiFileAuthState ? mod : mod.default
const makeWASocket = typeof mod.default === 'function' ? mod.default : (lib.default || lib.makeWASocket)
const { useMultiFileAuthState, DisconnectReason, Browsers, fetchLatestBaileysVersion } = lib

const MODE = process.argv[2] || 'send'
const AUTH_DIR = process.env.WA_AUTH_DIR || 'wa_auth'
const GROUP_NAME = process.env.WA_GROUP_NAME || 'Media Mentions'
const PHONE = (process.env.WA_PHONE || '').replace(/\D/g, '')
const OUTBOX = process.env.OUTBOX_FILE || 'outbox.json'
const POSTED = process.env.WA_POSTED_FILE || 'wa_posted.json'
const MAX_PER_RUN = Number(process.env.WA_MAX_PER_RUN || 5)
const MAX_AGE_HOURS = Number(process.env.WA_MAX_AGE_HOURS || 48)
const TEST = ['1', 'true'].includes(process.env.WA_TEST || '')
const NOTE = (process.env.WA_NOTE || '').trim()          // one-off plain message for the group

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const log = (...a) => console.log(...a)
const readJson = (file, fallback) => { try { return JSON.parse(fs.readFileSync(file, 'utf8')) } catch { return fallback } }
const norm = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase()
const sentCache = new Map()

// Tell the owner something on Telegram (pairing code, link result, problems).
async function telegram(text) {
  const token = process.env.TELEGRAM_BOT_TOKEN
  const chat = process.env.TELEGRAM_CHAT_ID || readJson('seen.json', {}).chat_id
  if (!token || !chat) return false
  try {
    const res = await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ chat_id: chat, text })
    })
    return res.ok
  } catch { return false }
}

async function run(task, { pair = false, timeoutMs = 120000 } = {}) {
  let { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR)
  const linked = () => Boolean(state.creds?.me?.id)
  let version
  try { version = (await fetchLatestBaileysVersion()).version } catch {}
  if (!pair && !linked()) throw new Error('This sender is not linked to WhatsApp yet. Run the "Link WhatsApp" workflow first.')

  return new Promise((resolve, reject) => {
    let done = false
    let sock
    let running = false
    const finish = (err, value) => {
      if (done) return
      done = true
      clearTimeout(timer)
      try { sock?.end(undefined) } catch {}
      err ? reject(err) : resolve(value)
    }
    const timer = setTimeout(() => finish(new Error('Timed out waiting for WhatsApp.')), timeoutMs)

    const start = async () => {
      let asked = false
      if (pair && !linked()) {           // every pairing attempt starts from a clean slate
        fs.rmSync(AUTH_DIR, { recursive: true, force: true })
        ;({ state, saveCreds } = await useMultiFileAuthState(AUTH_DIR))
      }
      sock = makeWASocket({
        auth: state,
        ...(version ? { version } : {}),
        logger: pino({ level: 'silent' }),
        browser: Browsers.ubuntu('Chrome'),
        printQRInTerminal: false,
        markOnlineOnConnect: false,
        syncFullHistory: false,
        generateHighQualityLinkPreview: true,
        getMessage: async (key) => sentCache.get(key.id)
      })
      sock.ev.on('creds.update', saveCreds)

      const askCode = async () => {
        if (asked || done || linked()) return
        asked = true
        try {
          const raw = await sock.requestPairingCode(PHONE)
          const code = raw && raw.length === 8 ? raw.slice(0, 4) + '-' + raw.slice(4) : raw
          log('\n==============================\n  WhatsApp pairing code: ' + code + '\n==============================\n')
          log('On the phone: WhatsApp > Settings > Linked devices > Link a device > Link with phone number instead.')
          await telegram('WhatsApp pairing code: ' + code + '\n\nOn the phone that has this WhatsApp account: Settings > Linked devices > Link a device > Link with phone number instead, then type the code. It expires in a couple of minutes.')
        } catch (e) {
          log('Could not get a pairing code: ' + (e?.message || e))
          asked = false
        }
      }
      if (pair && !linked()) setTimeout(askCode, 4000)

      sock.ev.on('connection.update', async (u) => {
        if (u.qr && pair) askCode()
        if (u.connection === 'open' && !running) {
          running = true
          try {
            const value = await task(sock)
            await sleep(15000)            // let WhatsApp finish delivery and save the session keys
            finish(null, value)
          } catch (e) { finish(e) }
        }
        if (u.connection === 'close' && !done) {
          const status = u.lastDisconnect?.error?.output?.statusCode
          log('Connection closed (status ' + status + ').')
          if (status === DisconnectReason.loggedOut && !(pair && !linked())) return finish(new Error('WhatsApp logged this sender out. Link it again.'))
          running = false
          await sleep(2000)
          if (!done) start().catch((e) => finish(e))   // normal after pairing: WhatsApp asks for a restart
        }
      })
    }
    start().catch((e) => finish(e))
  })
}

// Letters and digits only, so emoji, punctuation and spacing differences don't matter.
const loose = (s) => norm(s).replace(/[^\p{L}\p{N}]+/gu, '')

async function findGroup(sock) {
  const groups = Object.values(await sock.groupFetchAllParticipating())
  let matches = groups.filter((g) => norm(g.subject) === norm(GROUP_NAME))
  if (matches.length !== 1) {
    const relaxed = groups.filter((g) => loose(g.subject) === loose(GROUP_NAME))
    if (relaxed.length === 1) matches = relaxed
  }
  if (matches.length !== 1) {
    // Help the owner fix the name: show only groups whose name shares a word with the one asked for.
    const words = norm(GROUP_NAME).split(' ').filter((w) => w.length >= 4)
    const similar = groups.map((g) => g.subject).filter((n) => words.some((w) => norm(n).includes(w))).slice(0, 8)
    throw new Error(`Expected exactly one group named "${GROUP_NAME}", found ${matches.length} (this account is in ${groups.length} groups).` +
      (similar.length ? ' Similar names: ' + similar.map((n) => `"${n}"`).join(', ') : ' No group name contains a similar word.'))
  }
  return matches[0]
}

const UA = 'Mozilla/5.0 (compatible; mention-monitor/1.0; personal media monitoring)'

// Show Arabic links as readable text instead of long %D8%A3... codes.
function displayUrl(url) {
  try {
    const decoded = decodeURI(url)
    return /[\s<>"]/.test(decoded) ? url : decoded
  } catch { return url }
}

const LINK_ONLY = ['1', 'true'].includes(process.env.WA_LINK_ONLY || '')   // message text is just the link

function format(item) {
  if (LINK_ONLY) return displayUrl(item.url)
  return [item.title, item.source ? 'Source: ' + item.source : '', displayUrl(item.url)].filter(Boolean).join('\n')
}

async function download(url) {
  const res = await fetch(url, { headers: { 'User-Agent': UA, Accept: '*/*' }, redirect: 'follow', signal: AbortSignal.timeout(12000) })
  if (!res.ok) throw new Error('HTTP ' + res.status)
  return Buffer.from(await res.arrayBuffer())
}

// The page's own preview image, when the site lets us read the page.
async function findPageImage(url) {
  {
    try {
      const page = (await download(url)).toString('utf8')
      const m = page.match(/<meta[^>]+(?:property|name)=["'](?:og:image(?::secure_url)?|twitter:image(?::src)?)["'][^>]*?content=["']([^"']+)["']/i) ||
                page.match(/<meta[^>]+content=["']([^"']+)["'][^>]*?(?:property|name)=["'](?:og:image(?::secure_url)?|twitter:image(?::src)?)["']/i)
      if (m) return new URL(m[1].replace(/&amp;/g, '&'), url).href
    } catch {}
  }
  return ''
}

// Build the preview card (thumbnail, title, description) that WhatsApp shows under a link.
// Tries, in order: the article's own image, the image the news index had, the outlet's logo.
async function buildPreview(sock, item) {
  const shown = displayUrl(item.url)
  const host = new URL(item.url).hostname
  const candidates = []
  if (item.image) candidates.push(['article image', item.image])
  const pageImage = await findPageImage(item.url)
  if (pageImage && pageImage !== item.image) candidates.unshift(['article image', pageImage])
  // Fallback: your own picture if you added one to the repository, otherwise the outlet's logo.
  const own = ['whatsapp/fallback.jpg', 'whatsapp/fallback.jpeg', 'whatsapp/fallback.png'].find((f) => fs.existsSync(f))
  if (own) candidates.push(['your fallback photo', own])
  candidates.push(['outlet logo', `https://www.google.com/s2/favicons?domain=${host}&sz=256`])

  for (const [kind, imageUrl] of candidates) {
    try {
      const bytes = /^https?:/.test(imageUrl) ? await download(imageUrl) : fs.readFileSync(imageUrl)
      const { buffer } = await lib.extractImageThumb(bytes, 192)
      const preview = {
        'canonical-url': item.url, 'matched-text': shown,
        title: LINK_ONLY ? 'Instagram' : item.title,
        description: LINK_ONLY ? '' : (item.summary || item.source || host), jpegThumbnail: buffer
      }
      if (kind !== 'outlet logo') {
        try {                               // large card: upload the full image the way WhatsApp Web does
          const { imageMessage } = await lib.prepareWAMessageMedia({ image: bytes },
            { upload: sock.waUploadToServer, mediaTypeOverride: 'thumbnail-link', options: {} })
          if (imageMessage) preview.highQualityThumbnail = imageMessage
        } catch (e) { log('   large preview not available: ' + (e?.message || e)) }
      }
      return { preview, kind }
    } catch (e) { log(`   ${kind} failed: ` + (e?.message || e)) }
  }
  return { preview: null, kind: 'none' }
}

if (MODE === 'link') {
  if (!PHONE) { log('Set WA_PHONE to the number to link, digits only with country code.'); process.exit(2) }
  try {
    const subject = await run(async (sock) => {
      await sleep(5000)
      const group = await findGroup(sock)
      return group.subject
    }, { pair: true, timeoutMs: 7 * 60 * 1000 })
    // Start clean: everything found so far counts as already posted.
    fs.writeFileSync(POSTED, JSON.stringify(readJson(OUTBOX, []).map((i) => i.url), null, 1))
    log('Linked. Group found: ' + subject)
    await telegram('✅ WhatsApp sender linked. Group found: ' + subject + '\nNew mentions will be posted there from the next run.')
  } catch (e) {
    log('Linking did not finish: ' + (e?.message || e))
    await telegram('❌ WhatsApp linking did not finish: ' + (e?.message || e))
    process.exit(1)
  }
  process.exit(0)
}

if (MODE === 'send') {
  const outbox = readJson(OUTBOX, [])
  const posted = new Set(readJson(POSTED, []))
  const cutoff = Date.now() - MAX_AGE_HOURS * 3600 * 1000
  let queue = outbox.filter((i) => i.url && !posted.has(i.url) && Date.parse(i.found_at || 0) >= cutoff)
  if (TEST) queue = outbox.slice(-3)               // test: the last three, each with its preview, to your own chat
  queue = queue.slice(0, MAX_PER_RUN)
  if (!queue.length && !NOTE) { log('Nothing new for WhatsApp.'); process.exit(0) }
  try {
    const count = await run(async (sock) => {
      // A test goes to your own "Message yourself" chat, never to the group.
      const target = TEST ? lib.jidNormalizedUser(sock.user.id) : (await findGroup(sock)).id
      let sent = 0
      if (NOTE && !TEST) {
        const msg = await sock.sendMessage(target, { text: NOTE, linkPreview: null })
        if (msg?.key?.id) sentCache.set(msg.key.id, msg.message)
        log('Note posted to the group.')
        sent += 1
        await sleep(3000)
      }
      for (const item of queue) {
        const { preview: linkPreview, kind } = await buildPreview(sock, item)
        const msg = await sock.sendMessage(target, { text: format(item), linkPreview })
        if (msg?.key?.id) sentCache.set(msg.key.id, msg.message)
        sent += 1
        log((TEST ? 'Test sent to your own chat' : 'Posted to WhatsApp') + (linkPreview ? ` with thumbnail (${kind}): ` : ' WITHOUT thumbnail: ') + item.title.slice(0, 60))
        if (!TEST) {
          posted.add(item.url)
          fs.writeFileSync(POSTED, JSON.stringify([...posted].slice(-300), null, 1))
        }
        await sleep(4000 + Math.floor(Math.random() * 5000))
      }
      return sent
    }, { timeoutMs: 150000 })
    log(`WhatsApp: sent ${count}.`)
  } catch (e) {
    log('WhatsApp sending failed: ' + (e?.message || e))
    process.exit(1)
  }
  process.exit(0)
}

log('Unknown mode: ' + MODE)
process.exit(2)
