# AppleKeyStoreState

先按[适配流程](/zh/porting/platform)准备板级输入、修改源码、接入构建并逐步验证。

为所选用户态 ABI 提供 AppleKeyStore 状态查询和状态接口。

[源码仓库](https://github.com/UniXNU/AppleKeyStoreState).

该组件处理 AppleKeyStore selector 和所选 OS 配置使用的状态回调，运行时服务与符号记录在组件目录中。

密钥封装由软件完成：设备密钥来自板级通过 `native_aks_device_id` 返回的标识，keychain 用它存取条目。这不是硬件数据保护。不支持引用密钥操作和设备锁定。

没有 keybag 时，板级设置 `aks-sls=3`，在整机状态查询（句柄 `-3..0`）上上报无密码。在 macOS 构建（`XNU_TARGET_OS_OSX`）下，selector `17` 和 `35` 对按用户的 keybag 句柄（`< -3`）返回 `kIOReturnNotFound`（`0xe00002f0`），使 `LocalAuthentication` 回退通过 PAM/OpenDirectory 校验登录密码；可选弱符号回调 `native_aks_per_user_not_found`（`sheng` 上可通过 `aks-user-notfound=0` 关闭）和 `native_aks_call_detail` 提供板级覆盖与句柄诊断统计。

## 集成

组件目录记录实现范围、硬件与 OS 要求、板级依赖、源码版本、构建阶段、输出和运行时标识符。所选配置按依赖顺序运行构建命令。

```sh
./unixnu build kernel -D /path/to/device
```

[组件目录](/zh/reference/components)
