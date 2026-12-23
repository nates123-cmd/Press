import { useEffect, useState } from 'react'
import { sendToKindle, latestKindleSend } from '../lib/press'

const STUCK_MS = 90 * 1000

const when = (iso) => new Date(iso).toLocaleString('en-US', { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })

/* Send to Kindle, for the one profile that has it. The tap queues the ask;
 * the Beelink builds the book and copies it into KOReader on the Kindle,
 * inside half a minute when the Kindle is awake. Asleep or away, the send
 * waits and goes over the next time KOReader is open on the home network.
 * Sending again takes two taps. */
export function useKindle(articleId, enabled) {
  const [row, setRow] = useState(null)
  const [armed, setArmed] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [, tick] = useState(0)

  useEffect(() => {
    setRow(null); setArmed(false); setError(null)
    if (!enabled) return
    let live = true
    latestKindleSend(articleId).then((r) => { if (live) setRow(r) }).catch(() => {})
    return () => { live = false }
  }, [articleId, enabled])

  const waiting = row?.status === 'pending'
  // The sender writes this note when the Kindle does not answer.
  const asleep = waiting && (row.note || '').startsWith('waiting')
  useEffect(() => {
    if (!waiting) return
    const t = setInterval(() => {
      latestKindleSend(articleId).then(setRow).catch(() => {})
      tick((n) => n + 1)
    }, asleep ? 15000 : 3000)
    return () => clearInterval(t)
  }, [waiting, asleep, articleId])

  useEffect(() => {
    if (!armed) return
    const t = setTimeout(() => setArmed(false), 4000)
    return () => clearTimeout(t)
  }, [armed])

  const tap = async (e) => {
    e?.stopPropagation()
    if (busy || waiting) return
    if (row?.status === 'sent' && !armed) { setArmed(true); return }
    setArmed(false); setBusy(true); setError(null)
    try { await sendToKindle(articleId); setRow(await latestKindleSend(articleId)) }
    catch (err) { setError(err.message || 'Could not reach Press') }
    finally { setBusy(false) }
  }

  const stuck = waiting && Date.now() - new Date(row.requested_at).getTime() > STUCK_MS
  let label = 'Send to Kindle', short = 'Kindle', hint = 'Puts this article in KOReader on your Kindle, as a book.'
  if (error) { label = 'Could not send'; short = 'Failed'; hint = error }
  else if (asleep) { label = 'Waiting for Kindle'; short = 'Waiting'; hint = 'The Kindle is asleep or away. It goes over the next time KOReader is open on home Wi-Fi.' }
  else if (stuck) { label = 'Still sending'; short = 'Sending'; hint = 'The sender on the Beelink has not picked it up yet. It goes out when the box is back.' }
  else if (busy || waiting) { label = 'Sending to Kindle'; short = 'Sending'; hint = 'Building the book and copying it over. About half a minute.' }
  else if (armed) { label = 'Send again?'; short = 'Again?'; hint = 'Tap once more to send it again.' }
  else if (row?.status === 'sent') { label = 'Sent to Kindle'; short = 'Sent'; hint = `On the Kindle since ${when(row.sent_at || row.requested_at)}. In KOReader, under To Read.` }
  else if (row?.status === 'failed') { label = 'Kindle failed, try again'; short = 'Failed'; hint = row.error || 'The send did not go through.' }

  return { tap, label, short, hint, status: row?.status || null }
}

/* `k` is one useKindle() shared by every button for the same article, so the
 * top bar and the foot never disagree about whether it went. */
export function KindleButton({ k, short = false }) {
  return (
    <button className="comments-btn share-btn kindle-btn" onClick={k.tap} title={k.hint} aria-label={k.label}>
      {short ? <><span className="kindle-long">{k.label}</span><span className="kindle-short">{k.short}</span></> : k.label}
    </button>
  )
}
