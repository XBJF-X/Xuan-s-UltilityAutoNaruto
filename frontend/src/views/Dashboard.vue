<template>
  <div class="dashboard-page">
    <!-- v0.18 错误条幅：任务级（本次运行内已关闭）/ 框架级（调度器已停止）
         数据来自调度器快照的 alerts；每个配置独立（只读 activeConfigId 的快照） -->
    <TaskAlertBanner
      :alerts="alerts"
      @dismiss="dismissAlert"
      @restart="restartScheduler"
    />
    <div class="dashboard">
      <div class="panel-left">
        <div class="custom-card">
          <div class="custom-card-header">
            <span>任务状态</span>
            <n-button
              size="tiny"
              @click="loadTaskStatus"
              :loading="loadingTasks"
              :disabled="!appStore.activeConfigId"
              >刷新</n-button
            >
          </div>
          <div class="custom-card-body">
            <div v-if="!appStore.activeConfigId" class="card-empty">
              <n-empty description="请先在左侧选择配置" />
            </div>
            <div v-else-if="sortedTaskList.length === 0" class="card-empty">
              <n-empty description="无任务数据" />
            </div>
            <div v-else class="task-list">
              <div
                v-for="t in sortedTaskList"
                :key="t.name"
                class="task-item"
                :class="'status-' + t.status"
              >
                <div class="task-left">
                  <div class="task-row1">
                    <span class="task-priority-tag" :class="'tag-' + t.status">{{
                      t.status === 0 ? "执行" : t.status === 1 ? "就绪" : "等待"
                    }}</span>
                    <span class="task-priority">{{
                      padPriority(t.priority)
                    }}</span>
                    <span class="task-name">{{ t.name }}</span>
                  </div>
                  <div class="task-time">{{ formatNextExecute(t) }}</div>
                </div>
                <button
                  class="task-execute-btn"
                  @click="handleExecuteNow(t.name)"
                >
                  执行
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>
      <div class="panel-right">
        <LogPanel :config-id="appStore.activeConfigId" title="实时日志" />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted, onUnmounted } from "vue";
import { useMessage, useDialog } from "naive-ui";
import { useAppStore } from "@/stores/app";
import { schedulerApi } from "@/api/client";
import LogPanel from "@/components/LogPanel.vue";
import TaskAlertBanner from "@/components/TaskAlertBanner.vue";
import { useSchedulerControl } from "@/composables/useSchedulerControl";
import { useWebSocket } from "@/api/ws";

const appStore = useAppStore();
const message = useMessage();
const dialog = useDialog();
const loadingTasks = ref(false);
// 任务列表直接读 AppStore 中由 WS scheduler_snapshot 维护的状态快照（零轮询）
const taskList = computed(() => {
  const snap = appStore.schedulerSnapshots[appStore.activeConfigId as string];
  return snap?.tasks || [];
});
/** 错误条幅（任务级 / 框架级）：由后端 TaskFailureStore 推送，本次运行内有效 */
const alerts = computed<any[]>(
  () =>
    appStore.schedulerSnapshots[appStore.activeConfigId as string]?.alerts || [],
);
/** 本次运行内已因错误关闭的任务名：从任务列表里隐藏（配置里的 是否启用 没变） */
const failedNames = computed(() => {
  const names = new Set<string>();
  for (const alert of alerts.value) {
    if (alert?.scope === "task" && alert?.task_name) names.add(alert.task_name);
  }
  return names;
});

const { startScheduler } = useSchedulerControl();

// 通过 WebSocket 监听任务状态变化，自动刷新
const { onMessage, connected } = useWebSocket();
const unsubTaskState = onMessage((msg) => {
  // scheduler_snapshot 已直接写入 AppStore，无需再拉取；
  // task_state / status 作为向后兼容（旧后端无 snapshot 推送）触发兜底刷新
  if (msg.type === "task_state" || msg.type === "status") {
    loadTaskStatus();
  }
});

// 兜底轮询：**只在 WebSocket 断线时**才拉取。
// 之前是无条件每 5s 拉一次（与 WS 快照重复），既产生无谓的 JSON 解析/数组重建，
// 也让渲染进程多攒垃圾；WS 健康时快照已经是实时的（docs/webview-memory-plan.md §4.3）。
let _pollTimer: ReturnType<typeof setInterval> | null = null;
function startPolling() {
  stopPolling();
  if (!appStore.activeConfigId) return;
  loadTaskStatus();
  _pollTimer = setInterval(() => {
    if (!connected.value) loadTaskStatus();
  }, 5000);
}
function stopPolling() {
  if (_pollTimer) {
    clearInterval(_pollTimer);
    _pollTimer = null;
  }
}

watch(
  () => appStore.activeConfigId,
  () => {
    startPolling();
  },
);

function compareTasks(a: any, b: any) {
  if (a.status !== b.status) return a.status - b.status;
  if (a.next_execute !== b.next_execute) {
    if (a.next_execute && b.next_execute)
      return a.next_execute < b.next_execute ? -1 : 1;
    if (a.next_execute) return -1;
    if (b.next_execute) return 1;
  }
  if (a.priority !== b.priority) return a.priority - b.priority;
  if (a.base_priority !== b.base_priority)
    return a.base_priority - b.base_priority;
  return 0;
}

const sortedTaskList = computed(() =>
  [...taskList.value]
    .filter((t) => t.activated !== false && !failedNames.value.has(t.name))
    .sort(compareTasks),
);

/** 调试用：打印每次 API 返回的原始数据 */
watch(taskList, (val) => {
  if (val.length > 0) {
    console.debug(
      "[Dashboard] 任务列表原始数据:",
      JSON.stringify(
        val.map((t) => ({ name: t.name, activated: t.activated })),
      ),
    );
  }
});

function padPriority(p: number | null | undefined): string {
  const v = Math.max(-999, Math.min(999, p ?? 0));
  return "[" + v.toString() + "]";
}

function formatNextExecute(t: any) {
  if (!t.next_execute) return "下次执行：-";
  const parts = t.next_execute.split(" ");
  const dateStr = parts[0];
  const timeStr = parts[1] || "";
  if (!dateStr) return "下次执行：-";
  return "下次执行：" + dateStr + " " + timeStr;
}

async function loadTaskStatus() {
  if (!appStore.activeConfigId) {
    return;
  }
  // 切换配置中：Layout 正等待后端请求结束，跳过本次刷新，避免竞态/重复请求
  if (appStore.configSwitching) return;
  loadingTasks.value = true;
  try {
    const res = await schedulerApi.getTasks(appStore.activeConfigId);
    const raw = res.data || [];
    // 统一写入 AppStore 快照（ws scheduler_snapshot 持续覆盖，本轮询仅作兜底）
    // 阶段 5：走唯一写入口；mergeTasks 只覆盖 tasks，保留 WS 推送的 running/mode/alerts
    appStore.applySnapshot(appStore.activeConfigId, { tasks: raw },
      { mergeTasks: true, source: "poll" });
  } catch {
    // 拉取失败保留现有快照，不覆盖
  } finally {
    loadingTasks.value = false;
  }
}

/** 关闭单条错误条幅（不改变任务启用状态；任务级关闭需到任务配置里重新启用） */
async function dismissAlert(key: string) {
  if (!appStore.activeConfigId) return;
  try {
    const res = await schedulerApi.dismissTaskFailure(appStore.activeConfigId, key);
    const data: any = res.data || {};
    if (data.ok === false) {
      message.warning("该条错误已被移除或调度器未运行");
      return;
    }
    appStore.applySnapshot(
      appStore.activeConfigId,
      { alerts: data.alerts || [] },
      { mergeTasks: true, source: "poll" },
    );
  } catch (e: any) {
    message.error(e?.response?.data?.detail || e?.message || "关闭失败");
  }
}

/** 框架级错误后一键重启调度器（启动成功后后端会清空 alerts 并推送快照） */
async function restartScheduler() {
  try {
    await startScheduler();
    message.success("已请求启动调度器");
  } catch (e: any) {
    message.error(e?.message || "启动失败");
  }
}

/**
 * 立即执行任务。
 *
 * 后端默认按任务**自身排期窗口**校验：窗口外（已过期/未开始）会拒绝并返回原因，
 * 此时弹二次确认，用户确认后带 force 重新请求（忽略窗口强制执行）。
 */
const FORCEABLE_WINDOW_STATES = ["窗口已过期", "窗口未开始"];

async function handleExecuteNow(taskName: string, force = false) {
  if (!appStore.activeConfigId) return;
  try {
    const res = await schedulerApi.executeTask(
      appStore.activeConfigId,
      taskName,
      force,
    );
    const data: any = res.data || {};
    if (data.ok !== false) {
      message.success(`已请求立即执行：${taskName}`);
      return;
    }
    const reason = data.reason || "当前不满足立即执行条件";
    const schedule = data.schedule ? `\n排期：${data.schedule}` : "";
    // 非窗口原因（如任务已禁用）不给"强制执行"入口，直接提示
    if (force || !FORCEABLE_WINDOW_STATES.includes(data.window_state)) {
      message.warning(`无法立即执行「${taskName}」：${reason}`);
      return;
    }
    dialog.warning({
      title: "当前不在可执行窗口内",
      content:
        `任务「${taskName}」${reason}${schedule}\n` +
        "强制执行会跳过窗口校验：若游戏里该玩法尚未开放，任务会空跑到最长执行时长，期间其它任务无法执行。",
      positiveText: "强制执行",
      negativeText: "知道了",
      onPositiveClick: () => {
        handleExecuteNow(taskName, true);
      },
    });
  } catch (e: any) {
    message.error(
      `执行请求失败：${e?.response?.data?.detail || e?.message || e}`,
    );
  }
}

onMounted(() => {
  startPolling();
});
onUnmounted(() => {
  unsubTaskState();
  stopPolling();
});
</script>

<style scoped>
.dashboard-page {
  height: 100%;
  display: flex;
  flex-direction: column;
  padding: 8px;
  gap: 8px;
  overflow: hidden;
}
.dashboard {
  flex: 1;
  min-height: 0;
  display: flex;
  gap: 12px;
  overflow: hidden;
}
.panel-left {
  flex: 1;
  min-width: 350px;
  max-width: 350px;
  display: flex;
  flex-direction: column;
}
.panel-right {
  flex: 2;
  min-width: 0;
}
.custom-card {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-height: 0;
  background: #fff;
  border: 1px solid #e0e0e0;
  border-radius: 8px;
  overflow: hidden;
}
.custom-card-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 10px 16px;
  font-size: 17px;
  font-weight: 600;
  color: #333;
  border-bottom: 1px solid #eee;
  flex-shrink: 0;
  background: #fafafa;
}
.custom-card-body {
  flex: 1;
  overflow-y: auto;
  min-height: 0;
  padding: 8px;
}
.card-empty {
  display: flex;
  justify-content: center;
  align-items: center;
  height: 100%;
}
.task-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.task-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 4px 14px;
  background: #f8f9fa;
  border: 1px solid #e8e8e8;
  border-left: 4px solid #bbb;
  border-radius: 6px;
  transition: all 0.15s ease;
}
.task-item:hover {
  background: #f0f1f3;
  border-color: #ddd;
}
.task-item.status-0 {
  border-left-color: #52c41a;
  background: #f6ffee;
}
.task-item.status-1 {
  border-left-color: #faad14;
  background: #fffbe6;
}
.task-item.status-2 {
  border-left-color: #bbb;
}
.task-left {
  display: flex;
  flex-direction: column;
  gap: 4px;
  overflow: hidden;
  flex: 1;
  min-width: 0;
}
.task-row1 {
  display: flex;
  align-items: center;
  gap: 0px;
  min-width: 0;
}
.task-priority-tag {
  font-size: 12px;
  font-weight: 700;
  padding: 2px 6px;
  border-radius: 6px;
  flex-shrink: 0;
  color: #fff;
}
.tag-0 {
  background: #52c41a;
}
.tag-1 {
  background: #faad14;
}
.tag-2 {
  background: #bbb;
}
.task-priority {
  font-size: 12px;
  color: #888;
  font-weight: 700;
  flex-shrink: 0;
  font-family: "Consolas", monospace;
  min-width: 3em;
  text-align: right;
}
.task-name {
  font-size: 17px;
  color: #333;
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}
.task-time {
  font-size: 14px;
  color: #999;
  padding-left: 4px;
}
.task-execute-btn {
  font-size: 17px;
  font-weight: 700;
  background: transparent;
  border: none;
  color: #999;
  cursor: pointer;
  padding: 6px 14px;
  border-radius: 4px;
  flex-shrink: 0;
  transition: all 0.15s;
  align-self: center;
}
.task-execute-btn:hover {
  color: #1677ff;
  background: #e6f4ff;
}
.task-execute-btn:active {
  background: #bae0ff;
}
</style>
