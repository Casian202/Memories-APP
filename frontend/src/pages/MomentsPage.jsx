import { useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Clapperboard, Download, Film, Music, Plus, Play, RotateCcw, Search, Trash2, X, MoreVertical } from 'lucide-react'
import toast from 'react-hot-toast'
import { listMoments, createMoment, deleteMoment, downloadMomentBlob, listTrash, restoreMoment, purgeMoment } from '../services/moments'
import { listMusic, searchMusic, fetchMusic } from '../services/music'
import api from '../services/api'

const STATUS_LABEL = {
  pending: 'În așteptare',
  rendering: 'Se redă',
  done: 'Gata',
  error: 'Eroare',
}

function StatusBadge({ status }) {
  const styles = {
    pending: 'bg-black/5 text-gray-500',
    rendering: 'bg-primary text-white',
    done: 'bg-green-100 text-green-700',
    error: 'bg-red-100 text-red-700',
  }
  return (
    <span className={`text-xs rounded-full px-2.5 py-1 ${styles[status] || styles.pending}`}>
      {STATUS_LABEL[status] || status}
    </span>
  )
}

export default function MomentsPage() {
  const [searchParams] = useSearchParams()
  const presetEventId = searchParams.get('event') || ''

  const [moments, setMoments] = useState([])
  const [events, setEvents] = useState([])
  const [musicTracks, setMusicTracks] = useState([])
  const [showForm, setShowForm] = useState(Boolean(presetEventId))
  const [loading, setLoading] = useState(true)

  // Form state
  const [formEventIds, setFormEventIds] = useState(presetEventId ? [Number(presetEventId)] : [])
  const [formTitle, setFormTitle] = useState('')
  const [formMusicId, setFormMusicId] = useState('')
  const [formDuration, setFormDuration] = useState(30)
  const [formMode, setFormMode] = useState('mixed')
  const [formVertical, setFormVertical] = useState(false)
  const [formAnalyze, setFormAnalyze] = useState(false)
  const [formStyle, setFormStyle] = useState('')
  const [submitting, setSubmitting] = useState(false)

  // Music search/fetch inline
  const [musicQuery, setMusicQuery] = useState('')
  const [searchResults, setSearchResults] = useState([])
  const [searching, setSearching] = useState(false)

  // Video playback (blob URLs, since the download endpoint needs auth)
  const [videoUrls, setVideoUrls] = useState({})
  const [playing, setPlaying] = useState({})
  const [menuOpen, setMenuOpen] = useState(null)
  const [trash, setTrash] = useState([])
  const [showTrash, setShowTrash] = useState(false)

  const load = async () => {
    try {
      const [m, e, t, tr] = await Promise.all([
        listMoments(),
        api.get('/events').then(r => {
          const d = r.data
          // /api/events returns {events: [...]} — accept both shapes
          return Array.isArray(d) ? d : (d?.events ?? [])
        }),
        listMusic(),
        listTrash().catch(() => []),
      ])
      setMoments(Array.isArray(m) ? m : [])
      setEvents(Array.isArray(e) ? e : [])
      setMusicTracks(Array.isArray(t) ? t : [])
      setTrash(Array.isArray(tr) ? tr : [])
    } catch {
      toast.error('Nu am putut încărca momentele')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    load()
  }, [])

  // Poll while any moment is pending/rendering
  useEffect(() => {
    const hasActive = moments.some(m => m.status === 'pending' || m.status === 'rendering')
    if (!hasActive) return
    const t = setInterval(() => {
      listMoments().then(m => setMoments(Array.isArray(m) ? m : [])).catch(() => {})
    }, 3000)
    return () => clearInterval(t)
  }, [moments])

  const ensureVideoUrl = async (moment) => {
    if (videoUrls[moment.id] || moment.status !== 'done') return
    try {
      const url = await downloadMomentBlob(moment.id)
      setVideoUrls(prev => ({ ...prev, [moment.id]: url }))
    } catch {
      toast.error('Nu am putut încărca video-ul')
    }
  }

  useEffect(() => {
    moments.filter(m => m.status === 'done').forEach(ensureVideoUrl)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [moments])

  const handleSearch = async () => {
    if (!musicQuery.trim()) return
    setSearching(true)
    try {
      const res = await searchMusic(musicQuery.trim())
      setSearchResults(Array.isArray(res?.results) ? res.results : [])
    } catch {
      toast.error('Căutarea a eșuat')
    } finally {
      setSearching(false)
    }
  }

  const handleFetch = async (result) => {
    try {
      const track = await fetchMusic({
        url: result.stream_url || result.url,
        title: result.title,
      })
      toast.success('Piesă adăugată în library')
      setSearchResults([])
      setMusicQuery('')
      setFormMusicId(String(track.id))
      const t = await listMusic()
      setMusicTracks(Array.isArray(t) ? t : [])
    } catch {
      toast.error('Nu am putut descărca piesa')
    }
  }

  const handleSubmit = async (e) => {
    e.preventDefault()
    setSubmitting(true)
    try {
      await createMoment({
        event_ids: formEventIds.length ? formEventIds : null,
        title: formTitle || null,
        music_track_id: formMusicId ? Number(formMusicId) : null,
        duration_s: Number(formDuration),
        vertical: formVertical,
        mode: formMode,
        analyze_actions: formAnalyze,
        style: formStyle,
      })
      toast.success('Momentul a fost pornit')
      setShowForm(false)
      setFormTitle('')
      await load()
    } catch (err) {
      toast.error(err?.response?.data?.detail || 'Nu am putut crea momentul')
    } finally {
      setSubmitting(false)
    }
  }

  const handleDelete = async (id) => {
    if (!window.confirm('Mută momentul în Coș? (îl poți readuce oricând)')) return
    try {
      await deleteMoment(id)
      await load()
      toast.success('Moment mutat în Coș')
    } catch {
      toast.error('Nu am putut muta în Coș')
    }
  }

  const handleRestore = async (id) => {
    try {
      await restoreMoment(id)
      await load()
      toast.success('Moment readus')
    } catch {
      toast.error('Nu l-am putut readuce')
    }
  }

  const handlePurge = async (id) => {
    if (!window.confirm('Ștergi DEFINITIV acest moment? Nu poate fi readus.')) return
    try {
      await purgeMoment(id)
      await load()
      toast.success('Moment șters definitiv')
    } catch {
      toast.error('Nu l-am putut șterge')
    }
  }

  const handleDownload = async (moment) => {
    try {
      let url = videoUrls[moment.id]
      if (!url) {
        url = await downloadMomentBlob(moment.id)
        setVideoUrls(prev => ({ ...prev, [moment.id]: url }))
      }
      const a = document.createElement('a')
      a.href = url
      a.download = `moment_${moment.id}.mp4`
      document.body.appendChild(a)
      a.click()
      document.body.removeChild(a)
      toast.success('Download pornit')
    } catch {
      toast.error('Nu am putut descărca momentul')
    }
  }

  const togglePlay = (moment) => {
    setPlaying(prev => ({ ...prev, [moment.id]: !prev[moment.id] }))
  }

  const doneCount = useMemo(() => moments.filter(m => m.status === 'done').length, [moments])

  return (
    <div className="p-6 max-w-5xl mx-auto">
      <div className="page-header flex items-center justify-between mb-6">
        <div className="flex items-center gap-3">
          <Clapperboard className="w-7 h-7 text-primary" />
          <div>
            <h1 className="text-2xl font-semibold">Momente</h1>
            <p className="text-sm text-gray-500">
              Montage video generate automat din pozele și videoclipurile tale
              {doneCount > 0 && ` — ${doneCount} gata`}
            </p>
          </div>
        </div>
        <button
          className="btn btn-primary flex items-center gap-2"
          onClick={() => setShowForm(true)}
        >
          <Plus className="w-4 h-4" />
          Moment nou
        </button>
      </div>

      {showForm && (
        <div className="card p-5 mb-6">
          <div className="flex items-center justify-between mb-4">
            <h2 className="font-medium">Creează un moment</h2>
            <button className="btn-ghost" onClick={() => setShowForm(false)}>
              <X className="w-4 h-4" />
            </button>
          </div>
          <form onSubmit={handleSubmit} className="space-y-4">
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div>
                <div className="flex items-center justify-between mb-1">
                  <label className="label mb-0">Evenimente (selectează unul sau mai multe)</label>
                  <button
                    type="button"
                    className="btn-ghost text-xs"
                    onClick={() =>
                      setFormEventIds(formEventIds.length === events.length ? [] : events.map(e => e.id))
                    }
                  >
                    {formEventIds.length === events.length && events.length > 0 ? 'Deselectează' : 'Selectează toate'}
                  </button>
                </div>
                <div className="input max-h-40 overflow-y-auto space-y-1">
                  {events.length === 0 && <span className="text-sm text-gray-500">Niciun eveniment</span>}
                  {events.map(ev => (
                    <label key={ev.id} className="flex items-center gap-2 text-sm cursor-pointer">
                      <input
                        type="checkbox"
                        checked={formEventIds.includes(ev.id)}
                        onChange={e =>
                          setFormEventIds(prev =>
                            e.target.checked ? [...prev, ev.id] : prev.filter(x => x !== ev.id)
                          )
                        }
                      />
                      {ev.title}
                    </label>
                  ))}
                </div>
                <p className="text-xs text-gray-500 mt-1">
                  {formEventIds.length === 0 ? 'Niciun eveniment selectat = toată librăria' : `${formEventIds.length} selectat(e) — media se combine cronologic`}
                </p>
              </div>
              <div>
                <label className="label">Titlu</label>
                <input
                  className="input"
                  placeholder="Ex: Vacanța noastră"
                  value={formTitle}
                  onChange={e => setFormTitle(e.target.value)}
                />
              </div>
            </div>

            <div>
              <label className="label">Muzică din library (opțional)</label>
              <div className="flex gap-2">
                <select
                  className="input flex-1"
                  value={formMusicId}
                  onChange={e => setFormMusicId(e.target.value)}
                >
                  <option value="">Fără muzică</option>
                  {musicTracks.map(t => (
                    <option key={t.id} value={t.id}>
                      {t.title}{t.artist ? ` — ${t.artist}` : ''}
                    </option>
                  ))}
                </select>
              </div>
              <div className="flex gap-2 mt-2">
                <input
                  className="input flex-1"
                  placeholder="Caută online (ex: lofi, piano)"
                  value={musicQuery}
                  onChange={e => setMusicQuery(e.target.value)}
                  onKeyDown={e => e.key === 'Enter' && (e.preventDefault(), handleSearch())}
                />
                <button type="button" className="btn btn-ghost" onClick={handleSearch} disabled={searching}>
                  <Search className="w-4 h-4" />
                  {searching ? 'Caut...' : 'Caută'}
                </button>
              </div>
              {searchResults.length > 0 && (
                <div className="mt-2 space-y-1 max-h-40 overflow-y-auto">
                  {searchResults.map((r, i) => (
                    <button
                      key={i}
                      type="button"
                      className="w-full text-left px-3 py-2 rounded-lg hover:bg-black/5 text-sm flex items-center justify-between"
                      onClick={() => handleFetch(r)}
                    >
                      <span>{r.title}{r.artist ? ` — ${r.artist}` : ''}</span>
                      <Music className="w-4 h-4 text-gray-500" />
                    </button>
                  ))}
                </div>
              )}
            </div>

            <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
              <div>
                <label className="label">Durată (secunde)</label>
                <input
                  type="number" min="5" max="600" className="input"
                  value={formDuration}
                  onChange={e => setFormDuration(e.target.value)}
                />
              </div>
              <div>
                <label className="label">Mod</label>
                <select className="input" value={formMode} onChange={e => setFormMode(e.target.value)}>
                  <option value="mixed">Mix</option>
                  <option value="photos">Doar poze</option>
                  <option value="videos">Doar videoclipuri</option>
                </select>
              </div>
              <div>
                <label className="label">Stil</label>
                <select className="input" value={formStyle} onChange={e => setFormStyle(e.target.value)}>
                  <option value="">Montaj clasic</option>
                  <option value="trailer">Movie trailer (LLM)</option>
                </select>
              </div>
              <div className="flex flex-col gap-2 pb-2">
                <label className="flex items-center gap-2 text-sm">
                  <input
                    type="checkbox"
                    checked={formVertical}
                    onChange={e => setFormVertical(e.target.checked)}
                  />
                  Vertical (9:16)
                </label>
                <label className="flex items-center gap-2 text-sm">
                  <input
                    type="checkbox"
                    checked={formAnalyze}
                    onChange={e => setFormAnalyze(e.target.checked)}
                  />
                  Analiză acțiune (LLM) pentru clipuri
                </label>
              </div>
            </div>

            <button type="submit" className="btn btn-primary" disabled={submitting}>
              {submitting ? 'Se pornește...' : 'Generează moment'}
            </button>
          </form>
        </div>
      )}

      {loading ? (
        <div className="skeleton h-32" />
      ) : moments.length === 0 ? (
        <div className="card p-10 text-center">
          <Film className="w-10 h-10 mx-auto text-gray-500 mb-3" />
          <p className="text-gray-500">Niciun moment încă. Creează primul tău montage.</p>
        </div>
      ) : (
        <div className="space-y-4">
          {moments.map(m => (
            <div key={m.id} className="card p-5">
              {/* Header: title + status + discreet actions */}
              <div className="flex items-start justify-between mb-3">
                <div className="min-w-0">
                  <h3 className="font-medium text-lg truncate">{m.title || `Moment #${m.id}`}</h3>
                  <p className="text-xs text-gray-500 mt-0.5">
                    {new Date(m.created_at).toLocaleString('ro-RO')}
                  </p>
                </div>
                <div className="flex items-center gap-1 shrink-0">
                  <StatusBadge status={m.status} />
                  <div className="relative">
                    <button
                      className="btn-ghost p-2"
                      onClick={() => setMenuOpen(menuOpen === m.id ? null : m.id)}
                      aria-label="Mai multe acțiuni"
                    >
                      <MoreVertical className="w-4 h-4" />
                    </button>
                    {menuOpen === m.id && (
                      <div className="absolute right-0 top-full mt-1 w-44 card p-1 z-10 shadow-lg">
                        <button
                          className="w-full text-left px-3 py-2 rounded-lg hover:bg-black/5 text-sm flex items-center gap-2"
                          onClick={() => { setMenuOpen(null); handleDelete(m.id) }}
                        >
                          <Trash2 className="w-4 h-4" />
                          Mută în Coș
                        </button>
                      </div>
                    )}
                  </div>
                </div>
              </div>

              {/* Rendering / pending: calm progress */}
              {(m.status === 'rendering' || m.status === 'pending') && (
                <div className="mb-3">
                  <div className="h-1.5 rounded-full bg-black/5 overflow-hidden">
                    <div
                      className="h-full bg-primary transition-all"
                      style={{ width: `${m.progress || 0}%` }}
                    />
                  </div>
                  <p className="text-xs text-gray-500 mt-1.5">
                    {m.status === 'pending' ? 'În coadă...' : `Se redă ${m.progress || 0}%`}
                  </p>
                </div>
              )}

              {m.status === 'error' && (
                <p className="text-sm text-red-600 mb-2">{m.error_message || 'Randare eșuată'}</p>
              )}

              {/* Done: the finished moment becomes a player */}
              {m.status === 'done' && (
                <div>
                  {playing[m.id] ? (
                    <div className="relative">
                      <video
                        controls
                        autoPlay
                        className="w-full rounded-lg bg-black"
                        src={videoUrls[m.id]}
                      />
                      <button
                        className="absolute top-2 right-2 btn-ghost p-2 bg-black/40 text-white rounded-lg"
                        onClick={() => togglePlay(m)}
                        aria-label="Închide player-ul"
                      >
                        <X className="w-4 h-4" />
                      </button>
                    </div>
                  ) : (
                    <div className="flex items-center gap-3">
                      <button
                        className="btn btn-primary flex items-center gap-2 px-5 py-2.5"
                        onClick={() => togglePlay(m)}
                      >
                        <Play className="w-5 h-5" />
                        Redă
                      </button>
                      <button
                        className="btn btn-ghost flex items-center gap-2"
                        onClick={() => handleDownload(m)}
                      >
                        <Download className="w-4 h-4" />
                        Descarcă
                      </button>
                    </div>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>
      )}

      {trash.length > 0 && (
        <div className="mt-8">
          <button
            className="btn-ghost flex items-center gap-2 text-sm"
            onClick={() => setShowTrash(v => !v)}
          >
            <Trash2 className="w-4 h-4" />
            Coș ({trash.length})
          </button>
          {showTrash && (
            <div className="mt-3 space-y-2">
              {trash.map(m => (
                <div key={m.id} className="card p-3 flex items-center justify-between">
                  <div>
                    <span className="text-sm">{m.title || `Moment #${m.id}`}</span>
                    <span className="text-xs text-gray-500 ml-2">
                      {m.created_at ? new Date(m.created_at).toLocaleDateString('ro-RO') : ''}
                    </span>
                  </div>
                  <div className="flex items-center gap-2">
                    <button className="btn-ghost text-xs flex items-center gap-1" onClick={() => handleRestore(m.id)}>
                      <RotateCcw className="w-3.5 h-3.5" />
                      Readu
                    </button>
                    <button className="btn-ghost text-xs text-red-600 flex items-center gap-1" onClick={() => handlePurge(m.id)}>
                      <Trash2 className="w-3.5 h-3.5" />
                      Șterge definitiv
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
