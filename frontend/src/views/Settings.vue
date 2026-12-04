<template>
  <div class="settings-page">
    <div class="page-header">
      <span class="page-title">全局设置</span>
      <div class="header-actions">
        <n-button size="small" secondary @click="load">
          <template #icon><n-icon><RefreshOutlined /></n-icon></template>
          刷新
        </n-button>
      </div>
    </div>
    <div v-if="loading" class="loading-wrap">
      <n-spin size="large" />
    </div>
    <div v-else class="settings-scroll">
      <n-empty
        v-if="Object.keys(settings).length === 0"
        description="setting.ini 暂无配置项"
      />
      <div v-for="(items, section) in settings" :key="section" class="setting-card">
        <div class="card-title">{{ section }}</div>
        <div class="card-divider"></div>
        <div class="param-grid">
          <div v-for="(val, key) in items" :key="key" class="param-row">
            <div class="param-label">
              <div class="param-label-main">{{ displayKey(key) }}</div>
            </div>
            <!-- 模拟器安装路径：路径输入 + 浏览 + 检查环境（仅文件存在性校验） -->
            <template v-if="isInstallPath(section, key)">
              <div class="param-control install-path-control">
                <n-input
                  :value="val"
                  style="width: 320px"
                  :disabled="!!installChecking[key]"
                  @update:value="(v: string) => onInstallPathInput(key, v)"
                  @blur="(e: FocusEvent) => onInstallPathBlur(key, (e.target as HTMLInputElement).value)"
                />
                <n-button
                  size="small"
                  :loading="!!installChecking[key]"
                  @click="browseInstallPath(section, key)"
                  >浏览</n-button
                >
                <n-button
                  size="small"
                  type="primary"
                  secondary
                  :loading="!!installChecking[key]"
                  :disabled="!val.trim()"
                  @click="checkInstallPath(key)"
                  >检查环境</n-button
                >
              </div>
            </template>
            <!-- OCR 加速设备：下拉选择（auto / cpu / 具体 DXGI 适配器编号）。
                 DirectML 的 device_id 就是 DXGI 枚举序，0 通常是"接主显示的那块"，
                 双显卡笔记本上往往就是核显——所以不能再用固定 0。 -->
            <template v-else-if="isOcrDeviceKey(section, key)">
              <div class="param-control ocr-device-control">
                <n-select
                  :value="normalizeOcrValue(val)"
                  :options="ocrDeviceOptions"
                  :loading="ocrDevicesLoading"
                  style="width: 380px"
                  @update:value="(v: string) => onOcrDeviceChange(v)"
                />
                <n-button size="small" :loading="ocrDevicesLoading" @click="refreshOcrDevices">
                  重新探测
                </n-button>
              </div>
            </template>
            <div v-else class="param-control">
              <n-switch
                v-if="isBool(val)"
                :value="parseBool(val)"
                @update:value="(v: boolean) => onSet(section, key, String(v))"
              />
              <!-- 每日截图上限：最小值 100（低于 100 后端也会自动按 100 生效） -->
              <n-input-number
                v-else-if="isDailyShotLimit(section, key)"
                :value="parseNum(val)"
                :min="MIN_DAILY_SHOT_LIMIT"
                :step="10"
                style="width: 160px"
                @update:value="(v: number | null) => onSet(section, key, String(Math.max(MIN_DAILY_SHOT_LIMIT, Math.round(v ?? MIN_DAILY_SHOT_LIMIT))))"
              />
              <n-input-number
                v-else-if="isNum(val)"
                :value="parseNum(val)"
                style="width: 140px"
                @update:value="(v: number | null) => onSet(section, key, String(v ?? 0))"
              />
              <!-- 敏感项（GithubPAT / 二级密码）：密文显示 + 显隐切换，避免旁人直视 -->
              <n-input
                v-else-if="isSecretKey(section, key)"
                :value="val"
                type="password"
                show-password-on="click"
                :placeholder="key === 'GithubPAT' ? '留空 = 匿名调用（易被 GitHub 限流）' : ''"
                style="width: 320px"
                @update:value="(v: string) => onSet(section, key, v)"
              />
              <n-input
                v-else
                :value="val"
                style="width: 260px"
                @update:value="(v: string) => onSet(section, key, v)"
              />
            </div>
          </div>
          <!-- 每日截图上限说明：仅显示在「助手设置」卡片内 -->
          <div
            v-if="section === '助手设置' && isDailyShotLimit(section, DAILY_SHOT_LIMIT_KEY)"
            class="install-hint hint-default"
          >
            每个配置当天日志文件夹 screenshot 内保留的自动截图张数，超出后自动删除最早的截图；
            最小 {{ MIN_DAILY_SHOT_LIMIT }}（低于该值按 {{ MIN_DAILY_SHOT_LIMIT }} 生效）。
            顶栏「截图」按钮保存的用户截图不计入、不会被删除。
          </div>
          <!-- 安装路径校验提示：仅显示在「助手设置」卡片内 -->
          <div
            v-if="section === '助手设置' && installHint"
            class="install-hint"
            :class="'hint-' + installHintType"
          >
            {{ installHint }}
          </div>
          <!-- OCR 加速设备提示：显示当前解析结果 + 核显风险 + 低内存模式说明 -->
          <div
            v-if="section === '助手设置' && ocrDeviceHint"
            class="install-hint"
            :class="'hint-' + ocrHintType"
          >
            {{ ocrDeviceHint }}
          </div>
          <div v-if="section === '助手设置'" class="install-hint hint-default">
            OCR 加速设备：auto = 自动优先独显（跳过核显/虚拟显示/软件渲染适配器）；
            指定编号则用该适配器，探测不通过会自动回落到 auto。核显跑 DirectML 占用的是
            系统共享内存（会和模拟器抢），所以装了独显建议保持 auto 或指定独显。
            切换设备后旧设备占用的显存要重启程序才会释放。
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { NIcon, useMessage } from 'naive-ui'
import { RefreshOutlined } from '@vicons/material'
import { settingsApi, utilsApi } from '@/api/client'

const message = useMessage()
const loading = ref(true)

// 每日截图上限（[助手设置] 每日截图上限）：前端最小约束，与后端 MIN_DAILY_LIMIT 保持一致
const DAILY_SHOT_LIMIT_KEY = '每日截图上限'
const MIN_DAILY_SHOT_LIMIT = 100

const settings = ref<Record<string, Record<string, string>>>({})
// 安装路径输入缓冲（避免每次按键即保存）
const installPathInput: Record<string, string> = {}
// 检查环境进行中标记（key -> true）
const installChecking = ref<Record<string, boolean>>({})
// 检查环境结果提示
const installHint = ref('')
const installHintType = ref<'default' | 'success' | 'warning' | 'error'>('default')

// 是否为「助手设置」中的模拟器安装路径行（兼容历史遗留的小写 key）
function isInstallPath(section: string, key: string): boolean {
  if (section !== '助手设置') return false
  return key === 'MuMu安装路径' || key === '雷电安装路径' || key === 'mumu安装路径'
}

// 显示统一正确名称（历史遗留的小写 mumu安装路径 也显示为 MuMu安装路径）
const INSTALL_PATH_DISPLAY: Record<string, string> = {
  'MuMu安装路径': 'MuMu安装路径',
  'mumu安装路径': 'MuMu安装路径',
  '雷电安装路径': '雷电安装路径',
}

function displayKey(key: string): string {
  return INSTALL_PATH_DISPLAY[key] ?? key
}

function installPathMode(key: string): 'mumu' | 'ld' {
  return key === 'MuMu安装路径' || key === 'mumu安装路径' ? 'mumu' : 'ld'
}

function installPathTitle(key: string): string {
  return key === 'MuMu安装路径' || key === 'mumu安装路径'
    ? '选择 MuMu 模拟器安装目录'
    : '选择雷电模拟器安装目录'
}

// 安装路径选择引导：校验失败时弹窗告知应选择哪一层目录
function installPathGuide(key: string): string {
  if (key === 'MuMu安装路径' || key === 'mumu安装路径') {
    return (
      'MuMu 安装路径应选择模拟器安装根目录，例如 ...\\MuMuPlayer-12.0 或 ...\\MuMuPlayer，' +
      '请勿再向下选择子目录。' +
      '目录下应存在 MuMuManager.exe（shell 或 nx_main 子目录下）与 ' +
      'external_renderer_ipc.dll（shell\\sdk 子目录下）。'
    )
  }
  return (
    '雷电安装路径应选择模拟器安装根目录，例如 ...\\leidian\\LDPlayer9，' +
    '请勿再向下选择子目录。' +
    '目录下应存在 ldconsole.exe 与 ldopengl64.dll 文件。'
  )
}

// 是否为「助手设置」中的敏感项（密文显示，默认不透露已保存内容）
function isSecretKey(section: string, key: string): boolean {
  if (section !== '助手设置') return false
  return key === 'GithubPAT' || key === '二级密码'
}

/** 是否为「每日截图上限」（数字输入 + 最小值 100 + 说明文案） */
function isDailyShotLimit(section: string, key: string): boolean {
  return section === '助手设置' && key === DAILY_SHOT_LIMIT_KEY
}

function isBool(v: string): boolean {
  const s = (v ?? '').trim().toLowerCase()
  return s === 'true' || s === 'false'
}

function isNum(v: string): boolean {
  const s = (v ?? '').trim()
  if (!s) return false
  return /^-?\d+(\.\d+)?$/.test(s)
}

function parseBool(v: string): boolean {
  return v.trim().toLowerCase() === 'true'
}

function parseNum(v: string): number {
  const n = Number(v.trim())
  return Number.isFinite(n) ? n : 0
}

async function load() {
  loading.value = true
  try {
    const res = await settingsApi.getAll()
    settings.value = res.data ?? {}
    // 初始化路径输入缓冲
    Object.keys(settings.value).forEach((section) => {
      const items = settings.value[section]
      if (!items) return
      Object.keys(items).forEach((key) => {
        if (isInstallPath(section, key)) {
          installPathInput[key] = items[key] ?? ''
        }
      })
    })
    installHint.value = ''
    installHintType.value = 'default'
  } catch (e) {
    console.error('加载全局设置失败:', e)
    message.error('加载全局设置失败')
    settings.value = {}
  } finally {
    loading.value = false
  }
}

async function onSet(section: string, key: string, value: string) {
  try {
    await settingsApi.set(section, key, value)
    if (settings.value[section]) {
      settings.value[section][key] = value
    }
    // OCR 相关开关改动后：按新设置重建共享 OCR 引擎，并刷新"当前解析结果"
    if (section === '助手设置' && OCR_SETTING_KEYS.includes(key)) {
      await rebuildOcrEngine()
      await refreshOcrDevices()
    }
  } catch (e) {
    console.error('保存全局设置失败:', e)
    message.error(`保存 ${key} 失败`)
    load()
  }
}

// ===== OCR 加速设备（DirectML 的 device_id = DXGI 枚举序）=====
const OCR_DEVICE_KEY = 'OCR加速设备'
const OCR_LOW_MEMORY_KEY = 'OCR低内存模式'
const OCR_ENABLED_KEY = 'OCR加速'
const OCR_SETTING_KEYS = [OCR_ENABLED_KEY, OCR_DEVICE_KEY, OCR_LOW_MEMORY_KEY]

const OCR_KIND_CN: Record<string, string> = {
  discrete: '独显',
  integrated: '核显',
  virtual: '虚拟显示',
  software: '软件渲染',
  unknown: '未知',
  cpu: 'CPU',
}

const ocrDevicesLoading = ref(false)
const ocrAdapters = ref<any[]>([])
const ocrResolved = ref<any>(null)
const ocrRecommended = ref<number | null>(null)
const ocrHintType = ref<'default' | 'success' | 'warning' | 'error'>('default')
const ocrDeviceHint = ref('')

function isOcrDeviceKey(section: string, key: string): boolean {
  return section === '助手设置' && key === OCR_DEVICE_KEY
}

/** 设置值规范化：空 → auto；数字 → 去前导零；其它 → 小写 */
function normalizeOcrValue(v: string): string {
  const s = (v ?? '').trim().toLowerCase()
  if (!s) return 'auto'
  if (/^\d+$/.test(s)) return String(parseInt(s, 10))
  return s
}

const ocrDeviceOptions = computed(() => {
  const options: { label: string; value: string; disabled?: boolean }[] = [
    { label: '自动（推荐：优先独显）', value: 'auto' },
    { label: '不用 GPU（纯 CPU 推理，最省内存）', value: 'cpu' },
  ]
  for (const adapter of ocrAdapters.value) {
    const kind = OCR_KIND_CN[adapter.kind] ?? adapter.kind
    const vram = adapter.vram_mb ? `${adapter.vram_mb}MB` : '共享内存'
    const mark = adapter.recommended ? '  ← 推荐' : ''
    options.push({
      label: `#${adapter.index} ${adapter.name}（${kind}，${vram}）${mark}`,
      value: String(adapter.index),
      // 软件渲染/虚拟显示适配器选了也没用（DirectML 会静默回落 CPU），直接禁选
      disabled: adapter.kind === 'software' || adapter.kind === 'virtual',
    })
  }
  return options
})

async function refreshOcrDevices(refresh = false) {
  ocrDevicesLoading.value = true
  try {
    const res = await utilsApi.ocrDevices(refresh)
    const data = res.data ?? {}
    ocrAdapters.value = data.adapters ?? []
    ocrResolved.value = data.resolved ?? null
    ocrRecommended.value = data.recommended ?? null
    updateOcrDeviceHint(data)
  } catch (e) {
    console.error('获取 OCR 加速设备失败:', e)
    ocrDeviceHint.value = '获取 OCR 加速设备失败（可点「重新探测」重试）'
    ocrHintType.value = 'error'
  } finally {
    ocrDevicesLoading.value = false
  }
}

function updateOcrDeviceHint(data: any) {
  const items = settings.value['助手设置'] ?? {}
  if (String(items[OCR_ENABLED_KEY] ?? '').trim().toLowerCase() === 'false') {
    ocrDeviceHint.value = '[助手设置] OCR加速 已关闭：OCR 使用 CPU 推理（功能正常，速度较慢）。'
    ocrHintType.value = 'default'
    return
  }
  if (String(items[OCR_LOW_MEMORY_KEY] ?? '').trim().toLowerCase() === 'true') {
    ocrDeviceHint.value = '已开启 OCR 低内存模式：强制 CPU 推理，约省 230MB 常驻内存，代价是识别变慢。'
    ocrHintType.value = 'default'
    return
  }
  const resolved = data?.resolved ?? ocrResolved.value
  if (!resolved) {
    ocrDeviceHint.value = '尚未解析出 OCR 加速设备（首次识别时自动确定）。'
    ocrHintType.value = 'default'
    return
  }
  const accel = data?.accel ?? {}
  const predicted = accel?.device?.predicted ?? {}
  let text = `当前将使用：${resolved.label ?? ''}`
  if (predicted?.kind === 'integrated' || accel?.device?.suggest_discrete) {
    text += '。检测到本机有独显，建议改为「自动」或指定独显：核显跑 OCR 会占用系统共享内存并更慢。'
    ocrHintType.value = 'warning'
  } else if (resolved.use_gpu === false) {
    ocrHintType.value = 'default'
  } else {
    ocrHintType.value = 'success'
  }
  ocrDeviceHint.value = text
}

async function onOcrDeviceChange(value: string) {
  await onSet('助手设置', OCR_DEVICE_KEY, normalizeOcrValue(value))
  message.success('已切换 OCR 加速设备（旧设备占用的显存需重启程序才释放）')
}

async function rebuildOcrEngine() {
  try {
    await utilsApi.rebuildOcrEngine()
  } catch (e) {
    console.error('重建 OCR 引擎失败:', e)
    message.warning('OCR 引擎重建失败，改动将在下次识别时生效')
  }
}

// 安装路径输入：仅更新缓冲，不改动已渲染值（失焦/浏览选中时再保存）
function onInstallPathInput(key: string, v: string) {
  installPathInput[key] = v
}

async function onInstallPathBlur(key: string, v: string) {
  const value = (v ?? '').trim()
  installPathInput[key] = value
  // 与当前已保存值一致则无需保存
  const saved = settings.value['助手设置']?.[key] ?? ''
  if (value !== saved) {
    await onSet('助手设置', key, value)
  }
}

// 选择安装目录：浏览后立即保存并触发文件存在性校验
async function browseInstallPath(section: string, key: string) {
  try {
    const res = await utilsApi.browseFolder(installPathTitle(key))
    const data = res.data
    const path: string | null = data?.path || null
    if (!path) {
      // 用户取消（cancelled=true）静默；真实失败提示，避免"点了没反应"
      if (data && !data.cancelled) {
        message.warning(data.message || '选择安装目录失败')
      }
      return
    }
    installPathInput[key] = path
    await onSet(section, key, path)
    await checkInstallPath(key)
  } catch (e: any) {
    message.error(
      `选择安装目录失败：${e?.response?.data?.detail || e?.message || e}`,
    )
  }
}

// 检查环境：仅校验安装路径下关键文件是否存在（不含实例/分辨率，运行时约束由调度器启动时检测）
async function checkInstallPath(key: string) {
  const path = (installPathInput[key] ?? '').trim()
  if (!path) {
    installHint.value = '请先填写安装路径'
    installHintType.value = 'warning'
    message.warning(installPathGuide(key))
    return
  }
  // 校验前先持久化：确保"校验通过的路径"就是运行时（config.get_config）读取的 setting.ini 值。
  // 否则手输路径后直接点"检查环境"会校验未保存的输入缓冲，而调度器/截图读到的是 setting.ini
  // 旧值，导致"设置页校验通过、调度器却提示缺少文件"的不一致。
  const saved = settings.value['助手设置']?.[key] ?? ''
  if (path !== saved) {
    await onSet('助手设置', key, path)
  }
  installChecking.value[key] = true
  installHint.value = ''
  try {
    const res = await utilsApi.validateInstallPath(installPathMode(key), path)
    const d = res.data || {}
    if (d.ok) {
      installHint.value = '路径校验通过'
      installHintType.value = 'success'
    } else {
      const missing = (d.missing || []).join('、')
      installHint.value = `路径下缺少关键文件${missing ? '：' + missing : ''}`
      installHintType.value = 'error'
      // 校验失败时弹窗提示应选择哪一层目录
      message.warning(installPathGuide(key))
    }
  } catch (e: any) {
    installHint.value = `检查失败：${e?.response?.data?.detail || e?.message || e}`
    installHintType.value = 'error'
    message.warning(installPathGuide(key))
  } finally {
    installChecking.value[key] = false
  }
}

onMounted(() => {
  load()
  // OCR 加速设备清单：只有全局设置页需要（会建一次 DirectML 会话做探测，故不放在启动路径）
  refreshOcrDevices()
})
</script>

<style scoped>
.settings-page {
  height: 100%;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  padding: 16px;
  background: #f2f2f2;
}
.page-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 12px;
}
.header-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
.page-title {
  font-size: 20px;
  font-weight: 800;
  color: #2e2e2e;
}
.loading-wrap {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
}
.settings-scroll {
  flex: 1;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding-right: 4px;
}
.setting-card {
  background: rgba(195, 195, 195, 0.6);
  border: 1px solid rgba(255, 255, 255, 0.08);
  border-radius: 10px;
  padding: 12px 0;
}
.card-title {
  font-size: 16px;
  font-weight: 700;
  color: #474747;
  margin: 0 14px 6px;
  letter-spacing: 0.5px;
}
.card-divider {
  height: 1px;
  background: rgba(255, 255, 255, 0.08);
  margin: 0 14px 10px;
}
.param-grid {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 0 14px 0 24px;
}
.param-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  min-height: 40px;
}
.param-label {
  display: flex;
  flex-direction: column;
  gap: 1px;
  flex: 1;
  min-width: 0;
}
.param-label-main {
  font-size: 14px;
  font-weight: 600;
  color: #272727;
}
.param-control {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-shrink: 0;
  min-width: 80px;
}
.install-path-control {
  gap: 8px;
  flex-wrap: wrap;
}
.install-hint {
  font-size: 12px;
  line-height: 1.6;
  margin: -2px 0 2px 0;
}
.hint-success {
  color: #18a058;
}
.hint-default {
  color: #6d6d6d;
}
.hint-warning {
  color: #f0a020;
}
.hint-error {
  color: #d03050;
}
</style>