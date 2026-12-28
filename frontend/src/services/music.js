import api from './api'

// Music library: local uploads + online search/fetch (Audius -> Archive.org).

export const listMusic = () => api.get('/music').then(r => r.data)

export const uploadMusic = (file, title, artist) => {
  const form = new FormData()
  form.append('file', file)
  if (title) form.append('title', title)
  if (artist) form.append('artist', artist)
  return api.post('/music', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
  }).then(r => r.data)
}

export const deleteMusic = (id) => api.delete(`/music/${id}`)

export const searchMusic = (q) =>
  api.get('/music/search', { params: { q } }).then(r => r.data)

export const fetchMusic = (body) =>
  api.post('/music/fetch', body).then(r => r.data)
