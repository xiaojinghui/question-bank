export default defineNuxtPlugin((nuxtApp) => {
  const api = $fetch.create({
    baseURL: '/api/v1',
    onRequest({ options }) {
      // 每次请求都读取内存态 token，避免 cookie 写入竞态导致缺 Authorization 头。
      const token = nuxtApp.runWithContext(() => useState<string | null>('auth-token').value) as string | null
      if (token) {
        const headers = new Headers(options.headers)
        headers.set('Authorization', `Bearer ${token}`)
        options.headers = headers
      }
    },
    onResponseError({ response }) {
      // 后端尚未完成首次安装：跳转到安装向导
      if (response.status === 503 && response._data?.detail === 'setup_required') {
        nuxtApp.runWithContext(() => navigateTo('/setup'))
        return
      }
      if (response.status === 401) {
        nuxtApp.runWithContext(() => {
          useState<string | null>('auth-token').value = null
          return navigateTo('/login')
        })
      }
    }
  })

  return {
    provide: {
      api
    }
  }
})
