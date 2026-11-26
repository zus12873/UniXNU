# AppleKeyStoreState

Start with the [adaptation procedure](/porting/platform) for board inputs, source changes, build integration and verification order.

AppleKeyStore state queries and state hooks for the selected userland ABI.

[Source repository](https://github.com/UniXNU/AppleKeyStoreState).

The component handles AppleKeyStore selectors and the state callbacks used by the selected OS profile. Its runtime service and symbols are recorded in the catalog.

Key wrapping is software: the device key derives from the identity the board returns through `native_aks_device_id`, and the keychain uses it to store and read items. This is not hardware data protection. Reference key operations and device lock are unsupported.

Without a keybag the board sets `aks-sls=3`, which reports no passcode on device-level state queries (`-3..0`). On macOS builds (`XNU_TARGET_OS_OSX`), selectors `17` and `35` return `kIOReturnNotFound` (`0xe00002f0`) for per-user bag handles (`< -3`) so `LocalAuthentication` verifies the login password through PAM/OpenDirectory; optional weak callbacks `native_aks_per_user_not_found` (`aks-user-notfound=0` disables it on `sheng`) and `native_aks_call_detail` expose board overrides and per-handle telemetry.

## Integration

The catalog records implementation scope, hardware and OS requirements, board dependencies, revision, build stage, outputs, and runtime identifiers. The selected profile orders build commands by dependency.

```sh
./unixnu build kernel -D /path/to/device
```

[Component catalog](/reference/components)
