import { computed, ref } from 'vue'
import { toast } from 'vue-sonner'

interface ImportQueueTask {
  id: number
  original_filename: string
  status: 'pending' | 'processing'
}

interface ImportTaskDetail extends ImportQueueTask {
  status: 'pending' | 'processing' | 'completed' | 'failed' | 'cancelled'
  result_summary?: string
  error_message?: string
}

const activeTasks = ref<ImportQueueTask[]>([])
const knownStatuses = ref<Map<number, string>>(new Map())
let pollingTimer: ReturnType<typeof setInterval> | null = null
let isPolling = false
let hasStarted = false

const activeCount = computed(() => activeTasks.value.length)
const activeTaskCount = computed(() => activeTasks.value.length)

async function pollQueue(nuxtApp: ReturnType<typeof useNuxtApp>) {
  if (isPolling) return
  isPolling = true

  try {
    const { $api, $router } = nuxtApp
    const data = await $api<{ active_tasks: ImportQueueTask[] }>('/imports/queue-status')
    const currentTasks = data.active_tasks ?? []
    activeTasks.value = currentTasks

    const currentIds = new Set(currentTasks.map(task => task.id))
    for (const task of currentTasks) {
      knownStatuses.value.set(task.id, task.status)
    }

    const finishedIds = [...knownStatuses.value.entries()]
      .filter(([id, status]) => !currentIds.has(id) && ['pending', 'processing'].includes(status))
      .map(([id]) => id)

    for (const taskId of finishedIds) {
      const detail = await $api<ImportTaskDetail>(`/imports/${taskId}`)
      knownStatuses.value.set(taskId, detail.status)

      if (detail.status === 'completed') {
        toast.success('导入任务完成', {
          description: detail.original_filename,
          action: {
            label: '查看',
            onClick: () => $router.push(`/questions?import_task_id=${taskId}`),
          },
        })
      } else if (detail.status === 'failed') {
        toast.error('导入任务失败', {
          description: detail.error_message || detail.original_filename,
          action: {
            label: '查看',
            onClick: () => $router.push('/imports'),
          },
        })
      } else if (detail.status === 'cancelled') {
        toast.info('导入任务已取消', { description: detail.original_filename })
      }
    }

    for (const taskId of finishedIds) {
      if (!currentIds.has(taskId)) knownStatuses.value.delete(taskId)
    }
  } catch {
    // The next polling cycle will retry; unauthenticated layouts do not start polling.
  } finally {
    isPolling = false
  }
}

export function useImportQueue() {
  const { token } = useAuth()
  const nuxtApp = useNuxtApp()

  const start = () => {
    if (hasStarted || !token.value || pollingTimer) return
    hasStarted = true
    void pollQueue(nuxtApp)
    pollingTimer = setInterval(() => {
      void pollQueue(nuxtApp)
    }, 5000)
  }

  const stop = () => {
    if (pollingTimer) {
      clearInterval(pollingTimer)
      pollingTimer = null
    }
    hasStarted = false
  }

  return {
    activeTasks,
    activeCount,
    activeTaskCount,
    start,
    stop,
    refresh: pollQueue,
  }
}
