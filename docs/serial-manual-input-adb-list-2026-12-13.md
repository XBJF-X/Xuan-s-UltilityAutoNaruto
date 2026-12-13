# 串口手动输入与 ADB 列表缺失修复

> 日期：2026-12-13
> 现场：两个雷电模拟器已启动，但配置页「串口列表」列不出完整设备，也无法手动输入。

## 1. 串口列表为什么列不出设备

有两个独立原因。

### 1.1 UI 从未真正请求 `/serial-list`

`config_page._open_serial_list()` 旧实现直接把页面缓存里的 `self._serials` 交给弹窗：

```python
dialog = SerialListDialog(..., self._serials, ...)
```

但配置页初始化时 `_serials` 只包含当前配置的串口（`_fill_serials([current])`），
整个 UI 没有任何地方请求 `GET /api/device/{id}/serial-list`。

结果：

- 弹窗里只有当前串口；
- 即使模拟器已启动、ADB 里有很多设备，也不会显示。

修复：

- 打开弹窗时主动请求 `/serial-list`；
- 弹窗自身监听该响应并刷新列表；
- **请求期间显示「正在获取串口列表…」占位项**，不再先把缓存中的当前串口当作
  列表（否则会看到 1 个串口突然跳成 4 个）；
- 请求失败时显示失败原因，仍允许手动输入或重启 ADB。

### 1.2 adb server 冷启动时设备列表只返回一部分

实测（两个雷电实例）：

```text
adb server 冷启动后第一次查询：
emulator-5554 device
emulator-5556 device
emulator-5558 offline
emulator-5560 offline
```

约 0.5~4 秒后其余实例才变为 `device`。

旧 `get_adb_serials()`：

```python
devices = adb.device_list()   # 只返回当前 online 设备
for device in devices:
    if device.get_state() == "device":
        serials.append(...)
```

`device_list()` 本身会过滤掉 offline 实例，而且只查一次；所以冷启动瞬间会少设备。

修复：

- 改用 `adb.list()` 获取 `(serial, state)`，能看到 offline 状态；
- 等待所有可见设备变为 `device`，并连续稳定观察 1 秒；
- deadline 从**第一次查询返回后**开始算，避免第一次 `adb.list()` 自身阻塞 4 秒后立刻超时；
- 有设备长期 offline 时，超时后返回已在线项，不无限等待。

实际接口验证：

```text
GET  /api/device/Config_1/serial-list
     -> emulator-5554/5556/5558/5560（全部）

POST /api/device/Config_1/adb-restart
     -> ok=true，serials=全部 4 个（约 5.7s）
```

## 2. 手动输入串口

### 配置页

- 串口下拉框改为**可编辑**；
- 支持直接输入 `emulator-数字` 或 `127.0.0.1:端口`；
- 输入时自动把全角冒号 `：` 替换为半角 `:`；
- 输入框下方实时显示错误：
  - 不是 `emulator-` / `127.0.0.1:` 开头；
  - `emulator-` 后不是数字；
  - `127.0.0.1:` 后不是合法端口（1~65535）；
- 保存前再次校验，不合法不允许提交。

### 串口列表弹窗

- 新增「手动输入」输入框；
- 列表为空时仍可直接输入并确定；
- 同样支持全角冒号自动替换和格式错误提示；
- 列表中选中设备会清空手动输入，避免两个来源冲突。

## 3. 新增/修改文件

- `ui/serial_format.py`：串口规范化与格式校验（纯 UI 工具，不依赖 backend）；
- `ui/views/config_page.py`：可编辑串口框 + 行内错误 + 打开弹窗时刷新列表；
- `ui/dialogs/serial_list.py`：手动输入 + 自动刷新串口列表；
- `ui/resources/theme.py`：行内错误文字样式；
- `backend/api/device.py`：ADB 列表状态等待/稳定窗口；
- `backend/api/scheduler.py`：启动预检使用短等待（避免拖慢启动）。

## 4. 回归

新增 [verify_serial_manual_input.py](test_scene/verify_serial_manual_input.py)：

- ADB 列表等待 all-device；
- 空列表超时返回；
- 冷启动瞬时异常后恢复；
- 全角冒号自动替换；
- 非法前缀行内报错；
- 手动输入进入 changes；
- 串口弹窗手动输入/校验/列表刷新。

相关旧回归已同步：

- `verify_config_page.py`
- `verify_adb_ready_retry.py`
- `verify_qt_layering.py`

批量结果：**151/151 PASS**。
