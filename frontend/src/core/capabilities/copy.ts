const en = {
  platformTitle: "Platform provided",
  platformHint: "Shared capabilities managed through deployment configuration.",
  personalTitle: "My plugins",
  personalHint: "Your connections and settings are only used by your account.",
  install: "Configure plugin",
  name: "Connection name",
  url: "Server URL",
  authorization: "Authorization header (optional)",
  authorizationRequired: "Authorization header",
  access_token: "Access token",
  sign_secret: "Robot signing secret",
  webhook_key: "Robot webhook key (the key parameter in its URL)",
  save: "Save configuration",
  accountHint:
    "This configuration is saved to your account and is only used by your runs.",
  saved: "Configuration saved",
  unknown: "Not checked",
  required: "Account required",
  configured: "Credentials configured",
  notConfigured: "Not configured",
  connected: "Account connected",
  notRequired: "No account configured",
  catalogError: "Could not load the plugin directory",
  adapterError: "Integration status unavailable",
  installed: "Configured",
  selectionTitle: "Plugins and skills",
  plugins: "MCP plugins",
  skills: "Skills (including integration skills)",
  all: "Use all enabled",
  selected: "Choose capabilities",
  unavailable: "Unavailable",
  hint: "Choose the plugins and skills this agent can use. Changes apply on the next run, including delegated tasks.",
  version: "Catalog version",
  noPlugins: "No configured plugins",
  invalidUrl: "Enter an HTTP or HTTPS server URL.",
};
const zh: typeof en = {
  platformTitle: "平台提供",
  platformHint: "由平台统一配置，供所有用户使用。",
  personalTitle: "我的插件",
  personalHint: "连接和配置仅属于你的账号，其他用户无法使用。",
  install: "配置插件",
  name: "连接名称",
  url: "服务地址",
  authorization: "授权请求头（可选）",
  authorizationRequired: "授权请求头",
  access_token: "访问令牌（Access Token）",
  sign_secret: "机器人加签密钥",
  webhook_key: "机器人 Webhook 密钥（地址中的 key 参数）",
  save: "保存配置",
  accountHint: "这里的配置仅保存到你的账号，其他用户无法查看或使用。",
  saved: "配置已保存",
  unknown: "未检测",
  required: "需要连接账号",
  configured: "已配置凭据",
  notConfigured: "未配置",
  connected: "账号已连接",
  notRequired: "未配置账号",
  catalogError: "无法加载插件目录",
  adapterError: "无法获取集成状态",
  installed: "已配置",
  selectionTitle: "插件与技能",
  plugins: "MCP 插件",
  skills: "技能（包含集成技能）",
  all: "使用全部已启用能力",
  selected: "选择能力",
  unavailable: "当前不可用",
  hint: "选择此 Agent 使用的插件与技能，下次运行时生效，委派任务也会沿用。",
  version: "目录版本",
  noPlugins: "暂无已配置插件",
  invalidUrl: "请输入 HTTP 或 HTTPS 服务地址。",
};
export const capabilityCopy = (locale: string) =>
  locale === "zh-CN" ? zh : en;

/**
 * Computer Use panel copy. Blocker and refusal texts are keyed by the Gateway's
 * stable codes; an unknown code falls back to the server's own message.
 */
const computerUseEn = {
  rowReady: "Ready",
  rowNeedsSetup: "Setup needed",
  rowOff: "Off",
  statusHeading: "Status",
  statusLoading: "Checking Computer Use status…",
  statusUnavailable: "Computer Use status is unavailable.",
  statusMissing:
    "This deployment does not report Computer Use status. An administrator enables it in config.yaml.",
  refresh: "Refresh status",
  enabled: "Enabled in config.yaml",
  yes: "Yes",
  no: "No",
  runtime: "Desktop runtime",
  remoteRuntime: "Remote desktop runtime",
  localDriver: "Local driver on the Gateway host",
  endpoint: "Runtime endpoint",
  endpointConfigured: "Configured",
  endpointMissing: "Not configured",
  driver: "cua-driver",
  driverInstalled: "Version {version} installed",
  driverMissing: "Not installed (pinned version {version})",
  readiness: "Readiness",
  ready: "Ready for desktop sessions",
  notReady: "Not ready",
  blockersHeading: "What still needs attention",
  permissionsHeading: "macOS permissions",
  permissions: {
    accessibility: "Accessibility",
    screen_recording: "Screen Recording",
  } as Record<string, string>,
  granted: "Granted",
  missing: "Missing",
  notChecked: "Not checked",
  permissionsHint:
    "This page does not probe permissions. On a macOS host, grant Accessibility and Screen Recording to the DeerFlow host process in System Settings › Privacy & Security, then ask the agent to run computer_setup_status to confirm.",
  installHeading: "Local driver installation",
  installDescription:
    "Downloads the pinned MIT cua-driver {version} wheel, verifies its size and SHA-256 digest, and installs it on the Gateway host. Nothing else is installed.",
  installButton: "Install cua-driver",
  installing:
    "Installing cua-driver. Downloading and verifying the pinned wheel can take a minute.",
  installSucceeded: "cua-driver installed",
  installAdminOnly: "Only an administrator can install the driver.",
  installDone:
    "The pinned driver is installed. Desktop sessions start once every item above is resolved.",
  installUnavailable: "Installation is not available",
  refusals: {
    DISABLED:
      "Computer Use is disabled. An administrator sets computer_use.enabled to true in config.yaml.",
    BACKEND_NOT_LOCAL:
      "This deployment uses a remote desktop runtime, so nothing is installed on the Gateway host.",
    LOCAL_PRODUCTION:
      "The local driver is refused in production environments. Use a remote desktop runtime instead.",
    LOCAL_MULTI_USER:
      "The local driver requires single-user local mode (DEER_FLOW_AUTH_DISABLED=1 outside production). Multi-user deployments use a remote desktop runtime.",
    MULTI_PROCESS:
      "Computer Use needs a single Gateway process. Set GATEWAY_WORKERS=1 and deployment.multi_instance to false.",
    LOCAL_UNSUPPORTED_PLATFORM: "This platform has no pinned cua-driver build.",
  } as Record<string, string>,
  refusalFallback: "Host installation is not allowed in this deployment.",
  errors: {
    forbidden: "Only an administrator can install the driver.",
    refused:
      "The Gateway refused the installation because its configuration does not allow it. The status above has been refreshed.",
    unsupportedPlatform: "This platform has no pinned cua-driver build.",
    failed:
      "The driver download or verification failed. Check the Gateway log, then try again.",
    network:
      "The installation request did not complete. Refresh the status to see whether the driver was installed before you try again.",
  },
  blockers: {
    DISABLED: "computer_use.enabled is false in config.yaml.",
    HITL_DISABLED:
      "Turn on tool approvals: hitl_approval.enabled must be true before Computer Use tools are registered.",
    SESSION_START_NOT_ALWAYS_ASK:
      "Add computer_session_start to hitl_approval.always_ask_tools so every desktop session needs your approval.",
    INSTALL_NOT_ALWAYS_ASK:
      "Add computer_install to hitl_approval.always_ask_tools, or set computer_use.local_driver.allow_agent_install to false.",
    MULTI_PROCESS:
      "Computer Use sessions are process-local; run a single Gateway process.",
    LOCAL_PRODUCTION: "The local driver is refused in production environments.",
    LOCAL_MULTI_USER:
      "The local driver requires single-user local mode (DEER_FLOW_AUTH_DISABLED=1 outside production).",
    LOCAL_UNSUPPORTED_PLATFORM: "This platform has no pinned cua-driver build.",
    LOCAL_APPS_NOT_CONFIGURED:
      "List the applications the agent may control in computer_use.local_driver.apps.",
    LOCAL_DRIVER_NOT_INSTALLED:
      "The pinned cua-driver runtime is not installed on the Gateway host.",
    REMOTE_NOT_CONFIGURED:
      "Set computer_use.remote.base_url to the desktop runtime endpoint.",
    REMOTE_INSECURE_URL:
      "computer_use.remote.base_url would send the runtime token over plain HTTP. Use HTTPS, or set allow_insecure_http: true on a trusted private network.",
  } as Record<string, string>,
};
const computerUseZh: typeof computerUseEn = {
  rowReady: "已就绪",
  rowNeedsSetup: "需要配置",
  rowOff: "未启用",
  statusHeading: "状态",
  statusLoading: "正在检查桌面操作状态…",
  statusUnavailable: "无法获取桌面操作状态。",
  statusMissing:
    "当前部署未提供桌面操作状态。需由管理员在 config.yaml 中启用。",
  refresh: "刷新状态",
  enabled: "已在 config.yaml 中启用",
  yes: "是",
  no: "否",
  runtime: "桌面运行时",
  remoteRuntime: "远程桌面运行时",
  localDriver: "Gateway 主机上的本机驱动",
  endpoint: "运行时地址",
  endpointConfigured: "已配置",
  endpointMissing: "未配置",
  driver: "cua-driver",
  driverInstalled: "已安装 {version} 版本",
  driverMissing: "未安装（固定版本 {version}）",
  readiness: "就绪状态",
  ready: "可以开始桌面会话",
  notReady: "未就绪",
  blockersHeading: "仍需处理的事项",
  permissionsHeading: "macOS 权限",
  permissions: {
    accessibility: "辅助功能",
    screen_recording: "屏幕录制",
  },
  granted: "已授权",
  missing: "未授权",
  notChecked: "未检测",
  permissionsHint:
    "此页面不会检测权限。如果 Gateway 运行在 macOS 上，请在「系统设置 › 隐私与安全性」中为 DeerFlow 主机进程授予辅助功能和屏幕录制权限，然后让 Agent 运行 computer_setup_status 确认。",
  installHeading: "本机驱动安装",
  installDescription:
    "下载固定版本的 MIT cua-driver {version} wheel，校验文件大小和 SHA-256 摘要后安装到 Gateway 主机，不会安装其他内容。",
  installButton: "安装 cua-driver",
  installing:
    "正在安装 cua-driver。下载并校验固定版本的 wheel 可能需要一分钟左右。",
  installSucceeded: "cua-driver 已安装",
  installAdminOnly: "只有管理员可以安装驱动。",
  installDone: "固定版本的驱动已安装。上方事项全部处理后即可开始桌面会话。",
  installUnavailable: "当前无法安装",
  refusals: {
    DISABLED:
      "桌面操作未启用。需由管理员在 config.yaml 中将 computer_use.enabled 设为 true。",
    BACKEND_NOT_LOCAL:
      "当前部署使用远程桌面运行时，不会在 Gateway 主机上安装任何内容。",
    LOCAL_PRODUCTION: "生产环境禁止使用本机驱动，请改用远程桌面运行时。",
    LOCAL_MULTI_USER:
      "本机驱动仅支持单用户本地模式（非生产环境下设置 DEER_FLOW_AUTH_DISABLED=1）。多用户部署请使用远程桌面运行时。",
    MULTI_PROCESS:
      "桌面操作需要单个 Gateway 进程。请设置 GATEWAY_WORKERS=1，并将 deployment.multi_instance 设为 false。",
    LOCAL_UNSUPPORTED_PLATFORM: "当前平台没有固定版本的 cua-driver 构建。",
  },
  refusalFallback: "当前部署不允许在主机上安装。",
  errors: {
    forbidden: "只有管理员可以安装驱动。",
    refused: "Gateway 根据当前配置拒绝了安装，上方状态已刷新。",
    unsupportedPlatform: "当前平台没有固定版本的 cua-driver 构建。",
    failed: "驱动下载或校验失败。请查看 Gateway 日志后重试。",
    network:
      "安装请求未完成。请先刷新状态，确认驱动是否已安装，再决定是否重试。",
  },
  blockers: {
    DISABLED: "config.yaml 中的 computer_use.enabled 为 false。",
    HITL_DISABLED:
      "请开启工具审批：注册桌面操作工具前，hitl_approval.enabled 必须为 true。",
    SESSION_START_NOT_ALWAYS_ASK:
      "请将 computer_session_start 加入 hitl_approval.always_ask_tools，确保每次桌面会话都需要你批准。",
    INSTALL_NOT_ALWAYS_ASK:
      "请将 computer_install 加入 hitl_approval.always_ask_tools，或将 computer_use.local_driver.allow_agent_install 设为 false。",
    MULTI_PROCESS: "桌面会话只存在于单个进程中，请只运行一个 Gateway 进程。",
    LOCAL_PRODUCTION: "生产环境禁止使用本机驱动。",
    LOCAL_MULTI_USER:
      "本机驱动仅支持单用户本地模式（非生产环境下设置 DEER_FLOW_AUTH_DISABLED=1）。",
    LOCAL_UNSUPPORTED_PLATFORM: "当前平台没有固定版本的 cua-driver 构建。",
    LOCAL_APPS_NOT_CONFIGURED:
      "请在 computer_use.local_driver.apps 中列出 Agent 可以操作的应用。",
    LOCAL_DRIVER_NOT_INSTALLED:
      "Gateway 主机上尚未安装固定版本的 cua-driver 运行时。",
    REMOTE_NOT_CONFIGURED:
      "请将 computer_use.remote.base_url 设为桌面运行时地址。",
    REMOTE_INSECURE_URL:
      "computer_use.remote.base_url 会通过明文 HTTP 发送运行时令牌。请使用 HTTPS，或仅在可信私有网络中设置 allow_insecure_http: true。",
  },
};
export const computerUseCopy = (locale: string) =>
  locale === "zh-CN" ? computerUseZh : computerUseEn;
export type ComputerUseCopy = typeof computerUseEn;
