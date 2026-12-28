import api from './api'

// Moments: auto-generated video montages from event media.

export const listMoments = () => api.get('/moments').then(r => r.data)

export const getMoment = (id) => api.get(`/moments/${id}`).then(r => r.data)

export const createMoment = (payload) =>
  api.post('/moments', payload).then(r => r.data)

export const deleteMoment = (id) => api.delete(`/moments/${id}`)

export const listTrash = () => api.get('/moments/trash').then(r => r.data)

export const restoreMoment = (id) =>
  api.post(`/moments/${id}/restore`).then(r => r.data)

export const purgeMoment = (id) => api.delete(`/moments/${id}/purge`)

export const analyzeClip = (photoId) =>
  api.get('/moments/analyze', { params: { photo_id: photoId } }).then(r => r.data)

export const previewMoment = (params) =>
  api.get('/moments/preview', { params }).then(r => r.data)

// The download endpoint requires the Authorization header, so we fetch the
// file as a blob and hand the caller an object URL to use in a <video src>.
export const downloadMomentBlob = async (id) => {
  const res = await api.get(`/moments/${id}/download`, { responseType: 'blob' })
  return URL.createObjectURL(res.data)
}
