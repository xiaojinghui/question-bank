import { watch } from 'vue'
import type { User, LoginRequest, UserUpdatePassword } from '~/types'

export const useAuth = () => {
  // 内存态 token 作为唯一事实来源，避免 cookie 写入未落盘时的竞态。
  const token = useState<string | null>('auth-token', () => {
    if (import.meta.client) {
      return useCookie<string | null>('token', { maxAge: 60 * 60 * 24 * 7, path: '/' }).value
    }
    return null
  })

  // 同步内存态到持久化 cookie（供刷新后恢复登录态）。
  watch(token, (v) => {
    if (import.meta.client) {
      useCookie<string | null>('token', { maxAge: 60 * 60 * 24 * 7, path: '/' }).value = v
    }
  })

  const user = useState<User | null>('auth-user', () => null)
  const loading = useState<boolean>('auth-loading', () => false)

  const { $api } = useNuxtApp()

  const fetchUser = async (tokenOverride?: string): Promise<User | null> => {
    const activeToken = tokenOverride ?? token.value
    if (!activeToken) {
      user.value = null
      return null
    }
    
    try {
      loading.value = true
      const data = await $api<User>('/users/me', {
        headers: { Authorization: `Bearer ${activeToken}` }
      })
      user.value = data
      return data
    } catch (error) {
      console.error('Failed to fetch user', error)
      token.value = null
      user.value = null
      return null
    } finally {
      loading.value = false
    }
  }

  const login = async (credentials: LoginRequest) => {
    try {
      loading.value = true
      const formData = new FormData()
      formData.append('username', credentials.username)
      formData.append('password', credentials.password)
      
      const data = await $api<{ access_token: string, token_type: string }>('/login/access-token', {
        method: 'POST',
        body: formData
      })
      
      token.value = data.access_token
      // 校验令牌是否真的可用：拉取当前用户成功才算登录成功。
      // 否则（如手机端时钟偏差、Cookie 未持久化导致 /users/me 失败）
      // fetchUser 会清空 token，此处需抛出真实错误，避免"假成功"。
      const loggedInUser = await fetchUser(data.access_token)
      if (!loggedInUser) {
        token.value = null
        throw new Error('登录校验失败，请检查网络连接与设备时间后重试')
      }
      return true
    } catch (error) {
      console.error('Login failed', error)
      throw error
    } finally {
      loading.value = false
    }
  }

  const logout = async () => {
    try {
      if (token.value) {
        await $api('/logout', { method: 'POST' })
      }
    } catch (error) {
      console.error('Logout failed', error)
    } finally {
      token.value = null
      user.value = null
      navigateTo('/login')
    }
  }

  const changePassword = async (data: UserUpdatePassword) => {
    try {
      await $api('/users/me/password', {
        method: 'POST',
        body: data
      })
      return true
    } catch (error) {
      throw error
    }
  }

  return {
    token,
    user,
    loading,
    login,
    logout,
    fetchUser,
    changePassword
  }
}
