import type { LucideIcon } from "lucide-react";

import type { ItemMove, ItemState } from "@/core/bots/items";
import type { ThreadExecutionStatus } from "@/core/threads/types";

export interface Translations {
  sharing: {
    title: string;
    description: string;
    scope: string;
    expiry: string;
    hour: string;
    day: string;
    week: string;
    month: string;
    create: string;
    working: string;
    link: string;
    copy: string;
    copied: string;
    links: string;
    noLinks: string;
    revoke: string;
    revoked: string;
    expired: string;
    expires: string;
    loading: string;
    failed: string;
    unavailable: string;
    conflict: string;
    tooLarge: string;
    readOnly: string;
    fork: string;
    forking: string;
    missing: string;
    retry: string;
    artifacts: string;
    download: string;
    preview: string;
    close: string;
    you: string;
    assistant: string;
    tool: string;
    noPreview: string;
    previewNote: string;
    previewLimited: string;
  };
  bots: {
    items: string;
    itemsWake: string;
    itemsLoad: string;
    itemsReload: string;
    itemsBusy: string;
    itemsEmpty: string;
    itemsAsked: string;
    itemsOpen: string;
    itemsClosed: string;
    itemsVersionMissing: string;
    itemsUnavailable: string;
    itemsOutdated: string;
    itemsChanged: string;
    itemsOwner: string;
    itemTitle: string;
    itemCreate: string;
    itemPrompt: string;
    itemAsk: string;
    itemAnswerHint: string;
    itemFinal: string;
    itemKeep: string;
    itemConfirm: string;
    itemRefused: string;
    itemReason: string;
    itemUnknown: string;
    itemUnsent: string;
    itemRetry: string;
    itemDismiss: string;
    itemStates: Record<ItemState, string>;
    itemMoves: Record<ItemMove, string>;
    handoffRejected: string;
    blockedEditable: string;
    retryBot: string;
    retryWarning: string;
    retryConfirm: string;
    retryUnknown: string;
    retryAccepted: string;
    handoff: string;
    handoffScope: string;
    handoffTarget: string;
    chooseTarget: string;
    handoffExcerpt: string;
    handoffLimit: string;
    handoffEmpty: string;
    handoffReview: string;
    handoffBack: string;
    handoffSend: string;
    handoffPending: string;
    handoffChanged: string;
    handoffUnknown: string;
    handoffDone: string;
    handoffClose: string;
    tooMany: string;
    deerflowModels: string;
    searchModels: string;
    marketplace: string;
    marketHint: string;
    marketLink: string;
    mcp: string;
    mcpHint: string;
    mcpLink: string;
    searchMcp: string;
    notOffered: string;
    missingChoice: string;
    discardMissing: string;
    catalogUnavailable: string;
    unverifiedChoices: string;
    removeUnverified: string;
    edit: string;
    save: string;
    saving: string;
    saveFailed: string;
    profileChanged: string;
    reloadProfile: string;
    versionMissing: string;
    sleepFirst: string;
    avatar: string;
    upload: string;
    avatarError: string;
    model: string;
    automatic: string;
    fixture: string;
    unavailable: string;
    skills: string;
    skillHint: string;
    summarize: string;
    translate: string;
    plan: string;
    tools: string;
    toolHint: string;
    read_file: string;
    write_file: string;
    memory_add: string;
    memory_search: string;
    external_write: string;
    bash: string;
    remove: string;
    confirm: string;
    cancel: string;
    warning: string;
    deleting: string;
    cleanupFailed: string;
    deleteFailed: string;
    title: string;
    create: string;
    name: string;
    example: string;
    instructions: string;
    hint: string;
    intro: string;
    local: string;
    ownerDesk: string;
    denied: string;
    notEnrolled: string;
    held: string;
    privacy: string;
    disabled: string;
    offline: string;
    retry: string;
    missing: string;
    failed: string;
    sendFailed: string;
    back: string;
    message: string;
    send: string;
    waiting: string;
    partialReply: string;
    empty: string;
    blocked: string;
    sleeping: string;
    active: string;
    history: string;
    creating: string;
  };
  usage: {
    title: string;
    description: string;
    reportingNote: string;
    period: string;
    last7Days: string;
    last30Days: string;
    refresh: string;
    tokens: string;
    runs: string;
    inputTokens: string;
    outputTokens: string;
    cachedTokens: string;
    daily: string;
    dailyDetails: string;
    models: string;
    noUsage: string;
    unknown: string;
    timezoneNote: string;
    date: string;
    model: string;
    noModels: string;
    noRuns: string;
    recentRuns: string;
    recentRunsHint: string;
    status: string;
    allStatuses: string;
    pending: string;
    running: string;
    waitingForInput: string;
    success: string;
    error: string;
    timeout: string;
    interrupted: string;
    cancelled: string;
    unknownStatus: string;
    previous: string;
    next: string;
    page: (page: number) => string;
    started: string;
    duration: string;
    conversation: string;
    untitled: string;
    details: string;
    loadFailed: string;
    retry: string;
    forbidden: string;
    unavailable: string;
    databaseRequired: string;
    staticUnavailable: string;
    loading: string;
  };
  // Locale meta
  locale: {
    localName: string;
  };

  extensions: {
    title: string;
    navigation: string;
    search: string;
    loading: string;
    pageLoading: string;
    unavailable: string;
    retry: string;
    reload: string;
    reloadAll: string;
    all: string;
    notInstalled: string;
    enabledManaged: string;
    disabledManaged: string;
    deploymentHint: string;
    moduleUnavailable: string;
    noResults: string;
    catalogEntry: string;
    catalogHint: string;
    installationGuide: string;
    detail: {
      guide: string;
      gettingStarted: string;
      requirements: string;
      loaded: string;
      loadedHint: string;
      tools: string;
      pages: string;
      management: string;
      readyHint: string;
      disabledHint: string;
      failedHint: string;
      noPageHint: string;
      guideHint: string;
      registryMatch: string;
      registryMatchHint: string;
      technicalDetails: string;
      category: string;
      package: string;
      namespace: string;
      refresh: string;
      refreshHint: string;
    };
    directory: {
      allCategories: string;
      installed: string;
      installedTitle: string;
      installedHint: string;
      installedEmpty: string;
      installedFilteredEmpty: string;
      catalogTitle: string;
      catalogHint: string;
      examplesTitle: string;
      examplesHint: string;
      openAction: string;
      categories: {
        orchestration: string;
        knowledge: string;
        workspace: string;
        governance: string;
        examples: string;
        other: string;
      };
      hints: {
        orchestration: string;
        knowledge: string;
        workspace: string;
        governance: string;
        other: string;
      };
    };
    registryUnavailable: string;
    catalog: Record<
      "bookmarks" | "example",
      {
        title: string;
        description: string;
        gettingStarted?: { title: string; description: string }[];
        requirements?: string[];
      }
    >;
    pageUnavailable: string;
    pageUnavailableHint: string;
    viewAll: string;
    viewFailed: string;
    actionFailed: string;
    view: (name: string) => string;
    open: (name: string) => string;
  };

  capabilities: {
    toolsAndIntegrations: string;
    mcpConnections: {
      title: string;
      action: (action: string, name: string) => string;
      disconnect: string;
      reconnect: string;
      actionFailed: string;
      loadFailed: string;
      status: {
        disconnected: string;
        connected: string;
        reconnect_required: string;
        removed: string;
        unavailable: string;
      };
    };
    icon: {
      title: string;
      upload: string;
      change: string;
      reset: string;
      hint: string;
      singleServer: string;
      errors: { type: string; size: string; invalid: string };
    };
    directory: {
      categories: {
        office: string;
        knowledge: string;
        research: string;
        business: string;
        development: string;
        custom: string;
      };
      hints: {
        office: string;
        knowledge: string;
        research: string;
        business: string;
        development: string;
        custom: string;
      };
      connected: string;
      native: string;
      guide: string;
      candidate: string;
      view: string;
      allCategories: string;
      source: string;
      setup: string;
      notice: string;
      configured: string;
      nativeHint: string;
      guideHint: string;
      unknownStatus: string;
      notConnected: string;
    };
    integrationSkills: string;
    sharedSkills: string;
    title: string;
    description: string;
    plugins: string;
    skills: string;
    searchPlugins: string;
    searchSkills: string;
    allPlugins: string;
    installed: string;
    enabled: string;
    disabled: string;
    configure: string;
    details: string;
    addPlugin: string;
    builtin: string;
    community: string;
    custom: string;
    allSkills: string;
    availablePlugins: string;
    availableSkills: string;
    pluginHint: string;
    skillHint: string;
    noResults: string;
    larkName: string;
    larkDescription: string;
    larkTag: string;
    connect: string;
    notInstalled: string;
    mcpDescription: string;
    mcpLabel: string;
    pluginSettings: string;
    communityTitle: string;
    communityDescription: string;
    skillEnabled: string;
    manage: string;
  };

  // Common
  common: {
    home: string;
    settings: string;
    delete: string;
    edit: string;
    rename: string;
    renameFailed: string;
    share: string;
    openInNewWindow: string;
    close: string;
    more: string;
    search: string;
    loadMore: string;
    scrollToBottom: string;
    showingOf: (loaded: number, total: number) => string;
    download: string;
    thinking: string;
    artifacts: string;
    public: string;
    custom: string;
    notAvailableInDemoMode: string;
    loading: string;
    error: string;
    version: string;
    lastUpdated: string;
    code: string;
    preview: string;
    cancel: string;
    save: string;
    install: string;
    create: string;
    import: string;
    export: string;
    exportAsMarkdown: string;
    exportAsJSON: string;
    exportSuccess: string;
    exportFailed: string;
    regenerate: string;
    editAndRerun: string;
    updateAndRerun: string;
    editRerunWarning: string;
    branch: string;
    showArtifacts: string;
    browser: string;
    showBrowser: string;
  };

  browserStream: {
    connecting: string;
    disconnected: string;
    handshakeTimeout: string;
    connectionFailed: string;
  };

  computerUse: {
    panel: {
      title: string;
      controller: {
        idle: string;
        agent: string;
        you: string;
        human: string;
        unknown: string;
      };
      leaseRemaining: (time: string) => string;
      takeOver: string;
      takingOver: string;
      release: string;
      endSession: string;
      ending: string;
      sessionEndedToast: string;
      endFailed: string;
      expand: string;
      collapse: string;
      connecting: string;
      waitingForFrame: string;
      reconnect: string;
      retrying: string;
      handshakeTimeout: string;
      connectionFailed: string;
      sessionEnded: string;
      unavailableTitle: string;
      unavailableLocal: string;
      unavailableStream: string;
      viewOnly: string;
      takeOverHint: string;
      controlHint: string;
      stageLabel: string;
      frameAlt: string;
      pasteTooLong: (max: number) => string;
      dismiss: string;
      rejected: {
        CONTROLLER_BUSY: string;
        NOT_CONTROLLER: string;
        NO_FRAME: string;
        INVALID: string;
        BACKEND_ERROR: string;
        UNSUPPORTED: string;
      };
    };
    takeover: {
      title: string;
      instructions: string;
      instructionsUnavailable: string;
      instructionsStreamDisabled: string;
      sessionInactive: string;
      youHaveControl: string;
      releaseFailed: string;
      takeOver: string;
      release: string;
      done: string;
      cancel: string;
      answeredDone: string;
      answeredCancel: string;
    };
    tools: {
      setupStatus: string;
      sessionStart: string;
      install: string;
      observe: string;
      click: string;
      type: string;
      typeSecret: string;
      key: (key: string) => string;
      keyGeneric: string;
      scroll: string;
      drag: string;
      requestTakeover: string;
      sessionClose: string;
      generic: string;
      showLiveDesktop: string;
    };
  };

  skillUsage: {
    used: string;
    title: string;
    name: string;
    description: string;
    builtIn: string;
    custom: string;
    integration: string;
    legacy: string;
    copy: string;
    partial: string;
  };

  runDuration: {
    reasoning: string;
    working: string;
    completedIn: (duration: string) => string;
    description: string;
    lessThanSecond: string;
    hours: (value: number) => string;
    minutes: (value: number) => string;
    seconds: (value: number) => string;
    separator: string;
  };

  home: {
    docs: string;
    blog: string;
    searchDocs: string;
    searchDocsLabel: string;
    searchNoResults: string;
    searchLoadFailed: string;
    searchLoading: string;
  };

  // Welcome
  welcome: {
    greeting: string;
    description: string;
    createYourOwnSkill: string;
    createYourOwnSkillDescription: string;
  };

  // Clipboard
  clipboard: {
    copyToClipboard: string;
    copiedToClipboard: string;
    failedToCopyToClipboard: string;
    linkCopied: string;
  };

  artifactSelection: {
    rewrite: string;
    instructions: string;
    exactRequired: string;
    review: string;
    original: string;
    replacement: string;
    apply: string;
    applied: string;
    changed: string;
    limit: string;
  };

  artifactEditing: {
    unsaved: string;
    saving: string;
    saved: string;
    exit: string;
    discard: string;
    discardChanges: string;
    conflict: string;
    conflictShort: string;
    runInProgress: string;
    saveFailed: string;
  };

  artifactPreview: {
    preparingDownload: string;
    retryDownload: string;
    downloadFailed: string;
    downloadRequested: string;
    retry: string;
    unavailable: string;
    loadingPreview: string;
    resourcesUnavailable: string;
    limited: (previewSize: string, totalSize?: string) => string;
    loadFullFile: string;
    loadingFullFile: string;
    previewFailed: string;
    viewSource: string;
    missingTarget: string;
  };

  artifactTable: {
    title: string;
    header: string;
    column: (index: number) => string;
    total: (count: number) => string;
    sample: (count: number) => string;
    range: (start: number, end: number, limited: boolean) => string;
    columnsLimited: string;
    uneven: string;
    empty: string;
    incomplete: string;
    failed: string;
    retry: string;
    previous: string;
    next: string;
    cell: (row: number, column: number) => string;
    cellValue: string;
    missing: string;
    savedVersion: string;
  };

  artifactArchive: {
    downloadCurrent: (count: number) => string;
    currentVersionNotice: string;
    downloadFailed: string;
  };

  modelPicker: {
    search: string;
    provider: string;
    allProviders: string;
    noResults: string;
    recent: string;

    title: string;
    favorites: string;
    otherModels: string;
    noModels: string;
    favoriteModel: (displayName: string, name: string) => string;
    sessionOnly: string;
  };

  // Citations
  citations: {
    viewKnowledgeSource: (title: string) => string;
    sourcePages: (pages: string) => string;
    retrievedExcerpt: string;
    excerptTruncated: string;
    sourceUnavailable: string;
    knowledgeSourcesSummary: (count: number) => string;
    sourcesSummary: (count: number) => string;
    citeCount: (count: number) => string;
    copyReference: (title: string) => string;
    copiedReference: (title: string) => string;
  };

  // Workspace Changes
  workspaceChanges: {
    title: string;
    editedTitle: (count: number) => string;
    badge: (count: number, additions: number, deletions: number) => string;
    viewChanges: string;
    created: string;
    modified: string;
    deleted: string;
    openFile: string;
    loading: string;
    noChanges: string;
    diffUnavailable: string;
    binaryUnavailable: string;
    largeUnavailable: string;
    sensitiveUnavailable: string;
    truncatedUnavailable: string;
    symlinkUnavailable: string;
    truncatedSummary: string;
  };

  // Input Box
  inputBox: {
    mentionPicker: string;
    mentionSearch: string;
    mentionSkills: string;
    mentionFiles: string;
    mentionWorkers: string;
    mentionWorkersLimit: string;
    referencedWorkers: string;
    reselectEditedWorkers: string;
    removeEditedWorker: (name: string) => string;
    addEditedWorker: (name: string) => string;
    addEditedWorkerAt: (name: string, occurrence: number) => string;
    keepWorkerMentionsAsText: string;
    mentionExtensions: string;
    mentionExtensionsLimit: string;
    mentionConversations: string;
    mentionUpload: string;
    mentionEmpty: string;
    mentionLoadMore: string;
    mentionLoading: string;
    mentionFailed: string;
    mentionRetry: string;
    mentionAttaching: string;
    mentionAttachFailed: string;
    mentionMultipleSkills: string;
    mentionNoProject: string;
    mentionUnavailable: string;
    mentionClose: string;

    placeholder: string;
    disclaimer: string;
    createSkillPrompt: string;
    addAttachments: string;
    referenceConversations: string;
    referenceConversationsSearch: string;
    referenceConversationsEmpty: string;
    referenceConversationsLimit: (max: number) => string;
    referenceConversationsRemove: (title: string) => string;
    referencedConversations: string;
    removeProjectAttachment: string;
    inputPolish: string;
    inputPolishing: string;
    inputPolishNoChanges: string;
    inputPolishFailed: string;
    inputPolishReferenceMismatch: string;
    inputPolishUndo: string;
    inputPolishCancel: string;
    voiceInputStartLabel: string;
    voiceInputStopLabel: string;
    voiceInputStart: string;
    voiceInputStop: string;
    voiceInputListening: string;
    voiceInputStarting: string;
    voiceInputFinishing: string;
    voiceInputCancel: string;
    voiceInputUnsupported: string;
    voiceInputPermissionDenied: string;
    voiceInputMicrophoneUnavailable: string;
    voiceInputTooLarge: string;
    voiceInputUnavailable: string;
    voiceInputNoSpeech: string;
    voiceInputFailed: string;
    mode: string;
    flashMode: string;
    flashModeDescription: string;
    reasoningMode: string;
    reasoningModeDescription: string;
    proMode: string;
    proModeDescription: string;
    ultraMode: string;
    ultraModeDescription: string;
    reasoningEffort: string;
    reasoningEffortMinimal: string;
    reasoningEffortMinimalDescription: string;
    reasoningEffortLow: string;
    reasoningEffortLowDescription: string;
    reasoningEffortMedium: string;
    reasoningEffortMediumDescription: string;
    reasoningEffortHigh: string;
    reasoningEffortHighDescription: string;
    reasoningEffortXhigh: string;
    reasoningEffortXhighDescription: string;
    reasoningEffortMax: string;
    reasoningEffortMaxDescription: string;
    surpriseMe: string;
    surpriseMePrompt: string;
    acceptSuggestion: string;
    suggestionPlaceholderRequired: string;
    goalCommandDescription: string;
    compactCommandDescription: string;
    goalLabel: string;
    goalContinuing: string;
    goalContinuationTooltip: string;
    goalSet: string;
    goalCleared: string;
    goalNone: string;
    goalActive: string;
    goalFailed: string;
    goalTooLong: string;
    goalLengthCounter: string;
    goalBar: {
      regionLabel: string;
      inProgress: string;
      stopped: string;
      waitingForYou: string;
      waiting: string;
      paused: string;
      waitingApproval: string;
      autoContinuedOnce: string;
      autoContinuedMany: string;
      details: string;
      hideDetails: string;
      noteLabel: string;
      codeLabel: string;
      assumptionTooltip: string;
      announce: string;
      editLocked: string;
      busy: string;
      next: {
        limit: string;
        autoOff: string;
        noProgress: string;
        tokenCapped: string;
        loopCapped: string;
        recursionCapped: string;
        missingEvidence: string;
        runFailed: string;
        needsInputCard: string;
        needsInputReply: string;
        needsApproval: string;
        needsApprovalReload: string;
        external: string;
        unchecked: string;
        unknown: string;
        paused: string;
      };
      /** Why a check failed, without the "Couldn't check the goal" of its chip. */
      uncheckedReasons: {
        evaluatorFailed: string;
        noDurableEndOfTurn: string;
        threadChanged: string;
      };
    };
    compactSuccess: string;
    compactSkipped: string;
    compactFailed: string;
    suggestions: {
      suggestion: string;
      prompt: string;
      icon: LucideIcon;
    }[];
    suggestionsCreate: (
      | {
          suggestion: string;
          prompt: string;
          icon: LucideIcon;
        }
      | {
          type: "separator";
        }
    )[];
    pleaseWaitStreaming: string;
    send: string;
    runInputMode: string;
    queueMode: string;
    steerMode: string;
    queueModeHelp: string;
    steerModeHelp: string;
    runInputSend: string;
    runInputTextOnly: string;
    runInputUnsupported: string;
    runInputUnavailable: string;
    stopRun: string;
    runInputQueued: string;
    runInputSteering: string;
    runInputUnapplied: string;
    runInputRetry: string;
    runInputCancel: string;
    runInputDispatching: string;
    runInputReplayUnavailable: string;
    stopStreamingUnavailable: string;
    startTurnUnavailable: string;
  };

  // Sidebar
  sidebar: {
    recentChats: string;
    newChat: string;
    chats: string;
    demoChats: string;
    agents: string;
    scheduledTasks: string;
    featureDisabledTooltip: string;
    channels: string;
    more: string;
    customize: string;
    customizeDescription: string;
    menuGroup: string;
    moreGroup: string;
    dragToReorder: (name: string) => string;
    moveToMore: (name: string) => string;
    moveToMenu: (name: string) => string;
    pinnedHint: string;
    emptyMoreGroup: string;
    dragInstructions: string;
    dragRoleDescription: string;
    dragAnnounceStart: (name: string) => string;
    dragAnnounceOver: (name: string, target: string | null) => string;
    dragAnnounceEnd: (name: string, group: string | null) => string;
    dragAnnounceEndInPlace: (name: string) => string;
    dragAnnounceCancel: (name: string) => string;
  };
  coordinationTasks: {
    referenceInChat: string;
    referenceWorker: (title: string) => string;
    relations: string;
    previous: string;
    waiting: string;
    view: string;
    cancel: string;
    expand: string;
    back: string;
    switchWorker: string;
    artifacts: string;
    needsApproval: string;
    authorizationRequired: string;
    authorizationExpired: string;
    renewAuthorization: string;
    followUp: string;
    replyToWorker: string;
    replyPlaceholder: string;
    continueWorker: string;
    sendingReopensWorker: string;
    textOnly: string;
    loadFailed: string;
    actionFailed: string;
    retry: string;
    status: {
      queued: string;
      running: string;
      succeeded: string;
      failed: string;
      cancelling: string;
      cancelled: string;
    };
  };
  // Sidebar projects section
  projects: {
    title: string;
    newProject: string;
    namePlaceholder: string;
    moveToProject: string;
    moveToProjectHint: string;
    removeFromProject: string;
    archive: string;
    restore: string;
    deleteProject: string;
    deleteProjectConfirm: string;
    archived: string;
    empty: string;
    newChat: string;
    // Runtime states and actions
    create: string;
    createFailed: string;
    moveFailed: string;
    archiveFailed: string;
    restoreFailed: string;
    deleteFailed: string;
    switchToGrouped: string;
    switchToFlat: string;
    // Project page
    threads: string;
    threadsLoadFailed: string;
    untitled: string;
    settings: string;
    notFound: string;
    projectUnavailable: string;
    // Project page — Documents / Instructions tabs (Phase 2)
    documents: string;
    documentsEmptyTitle: string;
    documentsEmptyHint: string;
    instructions: string;
    instructionsPlaceholder: string;
    instructionsByteCount: (used: number, max: number) => string;
    instructionsTooLong: (max: number) => string;
    instructionsSaved: string;
    instructionsSaveFailed: string;
    instructionsConflict: string;
    instructionsReloadRequired: string;
    instructionsReload: string;
    instructionsEmpty: string;
    instructionsReviewed: string;
    // Project page — Documents tab shelf (Phase 2 Slice E)
    documentsShelf: string;
    documentsShelfHint: string;
    uploadDocuments: string;
    uploadingDocuments: string;
    uploadDocumentFailed: string;
    documentFromThread: (threadName: string, kind: string) => string;
    documentKindUpload: string;
    documentKindOutput: string;
    attachToThread: string;
    attachDialogTitle: string;
    attachDialogHint: string;
    attachNoThreads: string;
    attachFailed: string;
    attachedToThread: (name: string) => string;
    moveDocumentToTrash: string;
    moveDocumentToTrashTitle: string;
    moveDocumentToTrashConfirm: (name: string, days: number) => string;
    deleteDocumentFailed: string;
    contentMissing: string;
    previewUnsupported: string;
    archivedDocumentsBanner: string;
    conversationFiles: string;
    conversationFilesEmpty: string;
    threadFilesTruncated: (count: number) => string;
    threadFilesBrowseInThread: string;
    saveToProject: string;
    saveToProjectFailed: string;
    savedToProject: (name: string) => string;
    shelfNameLabel: string;
    viewTrash: string;
    documentsLoadFailed: string;
    threadFilesLoadFailed: string;
    memoryTitle: string;
    memoryAutoExtract: string;
    memoryDescription: string;
    memoryEmpty: string;
    memoryPromote: string;
    memoryPromoted: string;
    memorySaveFirst: string;
    memoryLoadFailed: string;
    memoryActionFailed: string;
    ruleTracking: {
      track: string;
      tracked: string;
      history: string;
      pending: string;
      pendingHint: string;
      current: string;
      quote: string;
      effectiveDate: string;
      retirementDate: string;
      replacement: string;
      replacementHint: string;
      replace: string;
      withdraw: string;
      ignore: string;
      more: string;
      unavailable: string;
      active: string;
      superseded: string;
      withdrawn: string;
      delete: string;
      deleteLabel: (content: string | null) => string;
      deleteTitle: string;
      deleteDescription: string;
    };
  };

  // Trash view (Projects Phase 2)
  trash: {
    title: string;
    empty: string;
    loadFailed: string;
    retry: string;
    originProject: (projectName: string) => string;
    unknownProject: string;
    retentionLeft: (days: number) => string;
    restore: string;
    restoreFailed: string;
    restoredToast: (name: string) => string;
    restoreMergedToast: (name: string) => string;
    restoreConflict: string;
    restorePickProjectTitle: string;
    restorePickProjectHint: string;
    deletePermanently: string;
    deletePermanentlyTitle: string;
    deletePermanentlyConfirm: (name: string) => string;
    purgeFailed: string;
    emptyTrash: string;
    emptyTrashTitle: string;
    emptyTrashConfirm: (count: number) => string;
    emptyTrashFailed: string;
  };

  // Knowledge scope for custom-agent chat
  knowledge: {
    scope: {
      title: string;
      description: string;
      buttonAll: string;
      buttonDisabled: string;
      buttonDatasets: (datasets: number) => string;
      buttonDatasetsAndDocuments: (
        datasets: number,
        documents: number,
      ) => string;
      allDatasets: string;
      selectedDatasets: string;
      disabled: string;
      allDocuments: string;
      selectedDocuments: string;
      searchDatasets: string;
      searchDocuments: string;
      selectedCount: (count: number) => string;
      files: string;
      notSearchable: string;
      loadFailed: string;
      selectionInvalid: string;
      previous: string;
      next: string;
      agentUnavailable: string;
      apply: string;
      historyAll: string;
      historyDisabled: string;
      historySelected: (datasets: number, documents: number) => string;
    };
  };

  // Thread-scoped MCP background tasks
  backgroundTasks: {
    label: string;
    title: string;
    description: string;
    active: string;
    recent: string;
    empty: string;
    emptyHint: string;
    loadFailed: string;
    retry: string;
    cancel: string;
    cancelling: string;
    cancelFailed: string;
    cancellationRetrying: (attempt: number) => string;
    notificationRetrying: (attempt: number) => string;
    notificationStopped: string;
    trackingDegraded: string;
    viewDetails: string;
    hideDetails: string;
    detailsFailed: string;
    result: string;
    resultArtifact: string;
    inputRequired: string;
    inputUnavailable: string;
    lastPollError: string;
    created: (time: string) => string;
    updated: (time: string) => string;
    status: {
      submitted: string;
      working: string;
      inputRequired: string;
      completed: string;
      failed: string;
      cancelled: string;
    };
  };

  subagentBatches: {
    label: string;
    title: string;
    description: string;
    followUpPending: string;
    followUpUnknown: string;
    outcomeUnknown: string;
    outcomeUnknownCount: (count: number) => string;
    outcomeUnknownHint: string;
    errorDetails: string;
    attemptId: string;
    followUpStopped: string;
    workerUnavailable: string;
    empty: string;
    emptyHint: string;
    loadFailed: string;
    active: string;
    recent: string;
    pause: string;
    resume: string;
    cancel: string;
    retryItem: string;
    exportResults: string;
    viewResult: string;
    resultTitle: string;
    resultDescription: string;
    report: string;
    evidence: string;
    noEvidence: string;
    acceptance: string;
    noReport: string;
    loadResultFailed: string;
    truncated: string;
    omittedEvidence: (count: number) => string;
    pagesLabel: string;
    viewItems: string;
    hideItems: string;
    itemsFailed: string;
    progress: (completed: number, total: number) => string;
    limits: (live: number, running: number) => string;
    status: {
      queued: string;
      running: string;
      paused: string;
      completed: string;
      failed: string;
      cancelled: string;
    };
  };

  // Scheduled tasks
  scheduledTasks: {
    timePreview: {
      loading: string;
      failed: string;
      retry: string;
      scheduled: string;
      next: string;
      random: string;
      end: string;
      different: string;
    };
    scheduleType: { cron: string; once: string; interval: string };
    preset: {
      label: string;
      hourly: string;
      daily: string;
      weekly: string;
      monthly: string;
      custom: string;
    };
    fields: {
      minute: string;
      time: string;
      weekday: string;
      dayOfMonth: string;
      cron: string;
      cronPlaceholder: string;
      runAt: string;
      invalidRunAt: string;
      timezone: string;
      unsupportedTimezone: string;
      intervalAmount: string;
      intervalUnit: string;
      intervalUnitSeconds: string;
      intervalUnitMinutes: string;
      intervalUnitHours: string;
      intervalMinHint: string;
    };
    weekdays: {
      mon: string;
      tue: string;
      wed: string;
      thu: string;
      fri: string;
      sat: string;
      sun: string;
    };
    preview: string;
    cronHelp: string;
    create: {
      agent: string;
      leadAgent: string;
    };
    search: { clear: string; noResults: string };
    page: {
      description: string;
      descriptionNoChat: string;
      newTask: string;
      tabs: { all: string; active: string; paused: string; finished: string };
      tabsLabel: string;
      search: string;
      emptyTitle: string;
      emptyBody: string;
      emptyBodyNoChat: string;
      threadFilter: string;
      showAll: string;
      schedulerOffTitle: string;
      schedulerOffBody: string;
      createBlocked: string;
      unavailableTitle: string;
      unavailableBody: string;
      selectHint: string;
      tabCount: string;
      loading: string;
      taskNotInChat: string;
    };
    time: {
      today: string;
      tomorrow: string;
      yesterday: string;
      yourTime: string;
    };
    /** Same as `time`, for use mid-sentence (lowercase in English). */
    timeInline: {
      today: string;
      tomorrow: string;
      yesterday: string;
      yourTime: string;
    };
    list: {
      next: string;
      pausedByAgentOn: string;
      autoPausedLine: string;
      finishedLimit: string;
      finishedEnd: string;
      runningNow: string;
    };
    detail: {
      agent: string;
      runsCount: string;
      runsCountOne: string;
      noRuns: string;
      loadFailed: string;
      runs: string;
      stopsWhen: string;
      does: string;
      goal: string;
      notes: string;
      history: string;
      next: string;
      firstRun: string;
      notWhilePaused: string;
      ifResumed: string;
      noMoreRuns: string;
      showAll: string;
      showLess: string;
      createdInChat: string;
      openChat: string;
      contextFresh: string;
      contextReuse: string;
      copyTaskId: string;
      copied: string;
      moreActions: string;
      agentLine: string;
    };
    stop: {
      pausesItself: string;
      reached: string;
      noRule: string;
      afterRuns: string;
      atTime: string;
      capRuns: string;
      capRunsUsed: string;
      capEnd: string;
      capBoth: string;
      trialsDontCount: string;
      autoPauseRule: string;
      goalTooltip: string;
    };
    notice: {
      pausedByAgentTitle: string;
      pausedByAgentBody: string;
      seeThatRun: string;
      autoPausedTitle: string;
      autoPausedBody: string;
      editGoal: string;
      openLatestRun: string;
      resumeAnyway: string;
      limitTitle: string;
      limitBodyRuns: string;
      limitBodyEnd: string;
      endTitle: string;
      extendLimit: string;
      onceFinished: string;
      onceFailed: string;
    };
    renew: {
      title: string;
      bodyRuns: string;
      bodyEnd: string;
      removeCap: string;
      removeCapBlocked: string;
      submit: string;
    };
    notificationGroup: {
      savedUnavailable: string;
      clearSaved: string;
      bind: string;
      bindWecom: string;
      bindQq: string;
      name: string;
      nameHint: string;
      refresh: string;
      bindInstructions: string;
      generating: string;
      bindFailed: string;
      command: string;
      expiresAt: string;
      copy: string;
      copied: string;
      copyFailed: string;
      newCode: string;
      close: string;
      label: string;
      detailLabel: string;
      none: string;
      personalHint: string;
      emptyHint: string;
      loading: string;
      unavailable: string;
      unavailableHint: string;
      unnamed: string;
      unnamedHint: string;
      loadFailed: string;
    };
    form: {
      createTitle: string;
      editTitle: string;
      title: string;
      instructions: string;
      instructionsHint: string;
      stopCondition: string;
      stopConditionHint: string;
      goal: string;
      goalHint: string;
      goalNeedsFresh: string;
      maxRuns: string;
      maxRunsHint: string;
      endAt: string;
      invalidEndAt: string;
      labelWithZone: string;
      contextLabel: string;
      clear: string;
      frequentNeedsCap: string;
      schedule: string;
      agent: string;
      advanced: string;
      contextFresh: string;
      contextReuse: string;
      chatId: string;
      reuseNoticeTitle: string;
      reuseNoticeDescription: string;
      create: string;
      save: string;
      required: string;
      endAtPassed: string;
      copySuffix: string;
    };
    actions: {
      edit: string;
      pause: string;
      resume: string;
      runNow: string;
      duplicate: string;
      delete: string;
      openTask: string;
      openChat: string;
      busyRunning: string;
      busyQueued: string;
      busyQueuedPaused: string;
      alreadyQueued: string;
      deleteTitle: string;
      deleteBody: string;
    };
    feedback: {
      created: string;
      saved: string;
      paused: string;
      resumed: string;
      resumedNoTime: string;
      deleted: string;
      trialStarted: string;
      trialQueued: string;
      alreadyQueued: string;
    };
    errors: {
      create: string;
      update: string;
      pause: string;
      resume: string;
      trigger: string;
      delete: string;
      withReason: string;
    };
    status: {
      enabled: string;
      paused: string;
      running: string;
      completed: string;
      failed: string;
      cancelled: string;
      pausedByAgent: string;
      autoPaused: string;
      deleted: string;
    };
    history: {
      navigation: string;
      newer: string;
      older: string;
      latest: string;
      page: string;
      paused: string;
      loading: string;
      loadFailed: string;
      retry: string;
      runNumber: string;
      tokens: string;
      continuations: string;
      details: string;
      listLabel: string;
      /** A queued run waiting for an execution slot. */
      waitingForSlot: string;
    };
    runTrigger: { scheduled: string; manual: string };
    runStatus: {
      queued: string;
      launching: string;
      running: string;
      success: string;
      unmet: string;
      failed: string;
      skipped: string;
      interrupted: string;
    };
    goal: {
      met: string;
      stopRequested: string;
      assumptionBadge: string;
      assumptionTooltip: string;
      unchecked: string;
      reasons: {
        missingEvidence: string;
        needsUserInput: string;
        externalWait: string;
        runFailed: string;
        goalNotMetYet: string;
        maxContinuations: string;
        noProgress: string;
        tokenCapped: string;
        loopCapped: string;
        recursionCapped: string;
        evaluatorFailed: string;
        noDurableEndOfTurn: string;
        threadChanged: string;
        noVerdict: string;
      };
    };
    runErrors: {
      restarted: string;
      leaseLost: string;
      queueTimeout: string;
      pausedWhileQueued: string;
      deletedWhileQueued: string;
      endReached: string;
      interrupted: string;
      launchFailed: string;
      failed: string;
    };
    apiErrors: {
      generic: string;
      invalidRequest: string;
      invalidSchedule: string;
      invalidScheduleType: string;
      invalidTimezone: string;
      intervalTooShort: string;
      intervalTooLong: string;
      onceInPast: string;
      onceTooSoon: string;
      onceTimePassed: string;
      invalidContextMode: string;
      reuseThreadRequiresThread: string;
      threadNotFound: string;
      invalidAssistant: string;
      unknownAssistant: string;
      invalidGoal: string;
      goalRequiresFreshThread: string;
      invalidStopCondition: string;
      invalidNotificationGroup: string;
      invalidMaxRuns: string;
      endAtInPast: string;
      endAtBeforeFirstRun: string;
      frequentRequiresLimit: string;
      maxRunsNotAboveUsed: string;
      limitsExhaustedRuns: string;
      limitsExhaustedEnd: string;
      taskNotFound: string;
      taskRunning: string;
      runQueued: string;
      taskChanged: string;
      taskFinished: string;
      taskQuotaExceeded: string;
      schedulerNotRunning: string;
      schedulerUnavailable: string;
      triggerFailed: string;
      permissionDenied: string;
    };
    /** One line in the originating chat per lifecycle event ("{title}" is rendered bold). */
    events: {
      stoppedWithCondition: string;
      stopped: string;
      autoPaused: string;
      finishedRuns: string;
      finishedOneRun: string;
      finishedEnd: string;
      /** A finish whose reason this client does not know. */
      finished: string;
      onceDone: string;
      onceFailed: string;
      /** `aria-label` of the line. */
      label: string;
      suffixLastFailed: string;
      suffixLastUnmet: string;
      suffixLastInterrupted: string;
      /** Shown in place of a missing task title. */
      untitledTask: string;
    };
    card: {
      runs: string;
      stopsWhen: string;
      results: string;
      resultsFresh: string;
      resultsReuse: string;
      footer: string;
      deleted: string;
      trialStarted: string;
      schedulerOff: string;
      refreshFailed: string;
      label: string;
    };
    runThread: {
      scheduledRun: string;
      trialRun: string;
      runNumber: string;
      instructions: string;
      stopsWhen: string;
      notes: string;
      openTask: string;
    };
    header: {
      countLabel: string;
      countLabelOne: string;
      runTask: string;
    };
    recipes: {
      label: string;
      trending: { title: string; desc: string; prompt: string };
      news: { title: string; desc: string; prompt: string };
      issues: { title: string; desc: string; prompt: string };
      weekly: { title: string; desc: string; prompt: string };
    };
  };

  // Agents
  agents: {
    title: string;
    description: string;
    newAgent: string;
    importAgent: string;
    importTitle: string;
    importDescription: string;
    importName: string;
    importInvalidFile: string;
    importSuccess: string;
    exportAgent: string;
    exportSuccess: string;
    emptyTitle: string;
    emptyDescription: string;
    featureDisabledTitle: string;
    featureDisabledDescription: string;
    chat: string;
    delete: string;
    deleteConfirm: string;
    deleteSuccess: string;
    newChat: string;
    createPageTitle: string;
    createPageSubtitle: string;
    nameStepTitle: string;
    nameStepHint: string;
    nameStepPlaceholder: string;
    nameStepContinue: string;
    nameStepInvalidError: string;
    nameStepAlreadyExistsError: string;
    nameStepNetworkError: string;
    nameStepCheckError: string;
    nameStepCheckErrorWithDetail: string;
    nameStepApiDisabledError: string;
    nameStepBootstrapMessage: string;
    save: string;
    saving: string;
    saveRequested: string;
    saveHint: string;
    saveCommandMessage: string;
    agentSaveFailed: string;
    agentCreatedPendingRefresh: string;
    more: string;
    agentCreated: string;
    startChatting: string;
    backToGallery: string;
    settings: string;
    settingsTitle: string;
    settingsDisplayName: string;
    settingsDisplayNameTooLong: string;
    settingsDisplayNameHint: string;
    settingsToolGroups: string;
    settingsToolGroupsHint: string;
    settingsToolGroupsAll: string;
    settingsToolGroupsLoadFailed: string;
    settingsToolGroupUnavailable: string;
    settingsDescription: string;
    settingsKnowledge: string;
    settingsKnowledgeHint: string;
    settingsKnowledgeReset: string;
    settingsKnowledgeSaveToolAccess: string;
    settingsModel: string;
    settingsModelDefault: string;
    settingsModelSwitchNeedsCatalog: string;
    settingsReasoningUnsupported: string;
    settingsThinkingRequiredHint: string;
    settingsReasoningUnsupportedHint: string;
    settingsTemperature: string;
    settingsTemperatureHint: string;
    settingsMaxTokens: string;
    settingsMaxTokensPlaceholder: string;
    settingsThinking: string;
    settingsThinkingOn: string;
    settingsThinkingOff: string;
    settingsReasoningEffort: string;
    settingsInherit: string;
    settingsSaved: string;
    settingsInvalidTemperature: string;
    settingsInvalidMaxTokens: string;
  };

  // Breadcrumb
  breadcrumb: {
    workspace: string;
    chats: string;
  };

  // Workspace
  workspace: {
    officialWebsite: string;
    githubTooltip: string;
    settingsAndMore: string;
    visitGithub: string;
    reportIssue: string;
    contactUs: string;
    about: string;
    logout: string;
    gatewayUnavailable: string;
    gatewayUnavailableRetrying: string;
    modelLoadFailed: string;
    modelLoadRetry: string;
    modelLoadRetrying: string;
  };

  // Conversation
  conversation: {
    noMessages: string;
    startConversation: string;
    branchCreated: string;
    branchFailed: string;
    streamReplayGap: string;
    sandboxBusy: string;
    streamServerError: (status: number) => string;
    outlineLabel: string;
    outlineAttachmentFallback: string;
  };

  // Chats
  chats: {
    runStatus: Record<
      Exclude<ThreadExecutionStatus, "stopped"> | "scheduled",
      string
    >;
    deleteChat: string;
    deleteConfirm: (title: string) => string;
    deleteFailed: string;
    noActiveChats: string;
    activeChats: string;
    archivedChats: string;
    archiveChat: string;
    restoreChat: string;
    archiveSuccess: string;
    restoreSuccess: string;
    archiveFailed: string;
    archiveDescription: string;
    undoArchive: string;
    noArchivedChats: string;
    noMatchingChats: string;
    loadChatsFailed: string;
    retryLoadChats: string;
    searchChats: string;
    branchLabel: (title: string, parentTitle: string) => string;
    loadMoreToSearch: string;
    loadingMore: string;
    loadOlderChats: string;
    pinChat: string;
    unpinChat: string;
    pinChatFailed: string;
  };

  // Thread origin and unread markers (sidebar and chats list)
  threads: {
    /** sr-only text and tooltip of the unread dot. */
    unread: string;
    /** Row `aria-label` of an unread thread: "{title}, unread". */
    unreadLabel: string;
    /**
     * The same with the origin marker's label first, so the row name keeps
     * it: "{origin}, {title}, unread".
     */
    unreadLabelWithOrigin: string;
    origin: {
      schedule: string;
      /** "From {provider}" for an IM channel thread; `provider` is already localized. */
      fromProvider: (provider: string) => string;
      github: string;
      extension: string;
      /** Localized IM provider names, keyed by provider id. */
      providers: {
        buzz: string;
        dingtalk: string;
        discord: string;
        feishu: string;
        github: string;
        qq: string;
        slack: string;
        telegram: string;
        wechat: string;
        wecom: string;
      };
    };
  };

  // Sidecar
  sidecar: {
    title: string;
    open: string;
    close: string;
    delete: string;
    deleteConfirm: string;
    deleteSuccess: string;
    deleteFailed: string;
    addToConversation: string;
    askInSideChat: string;
    reference: string;
    selectedTextFragment: string;
    selectedTextFragments: string;
    clearReferences: string;
    emptyTitle: string;
    emptyDescription: string;
    placeholder: string;
    send: string;
    sendFailed: string;
    noContext: string;
    continuing: string;
    selectionCrossesMessages: string;
  };

  // Channels
  channels: {
    title: string;
    connect: string;
    modify: string;
    reconnect: string;
    addConnection: string;
    reconnectForNotifications: string;
    linkPrivateChat: string;
    unlinkMyAccount: string;
    accountUnlinked: string;
    channelAdministration: string;
    disableChannel: string;
    disableTitle: (name: string) => string;
    disableDescription: (name: string) => string;
    adminSetupRequired: string;
    providerListUnavailable: string;
    connectionListUnavailable: string;
    runtimeSaved: string;
    connected: string;
    notConnected: string;
    pending: string;
    revoked: string;
    disabled: string;
    unconfigured: string;
    unavailable: string;
    unavailableShort: string;
    setupTitle: (name: string) => string;
    setupEditTitle: (name: string) => string;
    setupDescription: string;
    wechatQr: {
      restart: string;
      restartHint: string;
      restartKeepCommand: string;
      autoSave: string;
      verifyTitle: string;
      verifyDescription: string;
      verifyLabel: string;
      verifySubmit: string;
      verifying: string;
      network: string;
      invalid_response: string;
      verification_rejected: string;
      verification_blocked: string;
      already_bound: string;
      saved: string;
      savedDescription: string;
      bindTitle: string;
      bindDescription: string;
      bindWaiting: string;
      bindLoading: string;
      bindFailed: string;
      bindExpired: string;
      bindRetry: string;
      copyCommand: string;
      copied: string;
      copyFailed: string;
      connectedTitle: string;
      connectedDescription: string;
      done: string;

      methodLabel: string;
      tokenTitle: string;
      tokenDescription: string;
      tokenPlaceholder: string;
      tokenHint: string;
      privacy: string;
      waiting: string;
      scannedTitle: string;
      expiredTitle: string;
      failedTitle: string;
      login: string;
      manual: string;
      description: string;
      loading: string;
      imageTitle: string;
      scan: string;
      scanned: string;
      expired: string;
      failed: string;
      confirmed: string;
      retry: string;
    };
    /** The `/connect <code>` dialog for apps linked by messaging their bot. */
    bindingCode: {
      description: (provider: string) => string;
      loading: string;
      copy: string;
      copied: string;
      copyFailed: string;
      expiresAt: (time: string) => string;
      waiting: (provider: string) => string;
      checkConnections: string;
      connected: (provider: string) => string;
      done: string;
      expired: string;
      newCode: string;
      failed: string;
      tooManyCodes: string;
      retry: string;
    };
    saveAndConnect: string;
    saveChanges: string;
    descriptions: Record<string, string>;
    /** Whether scheduled-task updates reach this app (one muted line on the provider card). */
    scheduledUpdates: {
      dingtalkPrivateBinding: string;
      dingtalkRestricted: string;
      supported: string;
      supportedAfterConnect: string;
      unsupported: string;
    };
  };

  // Page titles (document title)
  pages: {
    appName: string;
    chats: string;
    newChat: string;
    untitled: string;
  };

  // Tool calls
  toolCalls: {
    details: string;
    failed: string;
    scheduleTaskPending: string;
    stopScheduledTaskPending: string;
    toolName: string;
    callId: string;
    input: string;
    result: string;
    error: string;
    noResult: string;
    emptyResult: string;
    truncated: string;
    moreSteps: (count: number) => string;
    lessSteps: string;
    executeCommand: string;
    presentFiles: string;
    needYourHelp: string;
    useTool: (toolName: string) => string;
    searchForRelatedInfo: string;
    searchForRelatedImages: string;
    searchFor: (query: string) => string;
    searchForRelatedImagesFor: (query: string) => string;
    searchOnWebFor: (query: string) => string;
    viewWebPage: string;
    listFolder: string;
    readFile: string;
    writeFile: string;
    clickToViewContent: string;
    writeTodos: string;
    skillInstallTooltip: string;
    browserNavigate: (url: string) => string;
    browserNavigateGeneric: string;
    browserClick: string;
    browserType: string;
    browserSnapshot: string;
    browserGetText: string;
    browserBack: string;
    browserScreenshot: string;
    browserClose: string;
    scheduleTaskCreate: string;
    scheduleTaskUpdate: string;
    scheduleTaskList: string;
    scheduleTaskPause: string;
    scheduleTaskResume: string;
    scheduleTaskDelete: string;
    scheduleTaskNote: string;
    scheduleTaskTrial: string;
    scheduleTaskGeneric: string;
    scheduleTaskFailed: string;
    stopScheduledTask: string;
  };

  humanInput: {
    answered: string;
    pending: string;
    readOnly: string;
    otherLabel: string;
    otherPlaceholder: string;
    submit: string;
    emptyError: string;
    requiredError: string;
    requiredA11yLabel: string;
    selectPlaceholder: string;
    answeredValue: (value: string) => string;
    approval: {
      modeLabel: string;
      modeAsk: string;
      modeAuto: string;
      modeFull: string;
      askDescription: string;
      autoDescription: string;
      fullDescription: string;
      approveThread: string;
      grantScope: string;
      editArguments: string;
      fullArguments: string;
      invalidArguments: string;
      revokeGrants: string;
      grantsRevoked: string;
      childApproval: string;
      title: string;
      description: string;
      waiting: string;
      loading: string;
      loadFailed: string;
      reload: string;
      approve: string;
      reject: string;
      approveAll: string;
      rejectAll: string;
      legacyRecovery: string;
      submitDecisions: string;
      reasonLabel: string;
      reasonPlaceholder: string;
      submitFailed: string;
      submitTimeout: string;
      featureDisabled: string;
      noPending: string;
    };
  };

  // Uploads
  uploads: {
    status: {
      pending: string;
      uploading: string;
      uploaded: string;
      failed: string;
      cancelled: string;
    };
    cancelUpload: string;
    retryUpload: string;
    notReady: string;
    attachment: string;
    image: string;
    removeAttachment: (filename: string) => string;
    uploading: string;
    uploadingFiles: string;
    limitsHint: (
      maxFiles: number,
      maxFileSize: string,
      maxTotalSize: string,
    ) => string;
    filesTooLarge: (files: string, maxFileSize: string) => string;
    tooManyFiles: (count: number, maxFiles: number) => string;
    totalSizeTooLarge: (count: number, maxTotalSize: string) => string;
  };

  // Subtasks
  subtasks: {
    subtask: string;
    stepsUnavailable: string;
    executing: (count: number) => string;
    in_progress: string;
    completed: string;
    failed: string;
  };

  // Token Usage
  tokenUsage: {
    title: string;
    label: string;
    input: string;
    output: string;
    total: string;
    view: string;
    unavailable: string;
    unavailableShort: string;
    collecting: string;
    note: string;
    presets: {
      off: string;
      summary: string;
      perTurn: string;
      debug: string;
    };
    presetDescriptions: {
      off: string;
      summary: string;
      perTurn: string;
      debug: string;
    };
    finalAnswer: string;
    stepTotal: string;
    sharedAttribution: string;
    subagent: (description: string) => string;
    startTodo: (content: string) => string;
    completeTodo: (content: string) => string;
    updateTodo: (content: string) => string;
    removeTodo: (content: string) => string;
  };

  contextUsage: {
    label: string;
    title: string;
    badgeAriaLabel: (percentage: string) => string;
    breakdownTitle: string;
    ringAriaLabel: (percentage: string) => string;
    ringAriaLabelNoWindow: (tokens: string) => string;
    ringAriaLabelEmpty: string;
    usedOfWindow: (used: string, total: string) => string;
    usedOnly: (used: string) => string;
    remaining: (remaining: string) => string;
    shareOfWindow: string;
    shareOfUsed: string;
    empty: string;
    categories: {
      systemPrompt: string;
      tools: string;
      skills: string;
      memoryContext: string;
      conversation: string;
    };
    subcategories: {
      builtinTools: string;
      mcpTools: string;
      memory: string;
      taskState: string;
      otherInjection: string;
      conversationMessages: string;
      toolResults: string;
    };
  };

  // Shortcuts
  workspaceSearch: {
    title: string;
    description: string;
    placeholder: string;
    open: string;
    all: string;
    threads: string;
    messages: string;
    includeArchived: string;
    archived: string;
    recent: string;
    searching: string;
    indexing: string;
    unavailable: string;
    unsupported: string;
    error: string;
    empty: string;
    more: string;
    retry: string;
    hint: string;
    user: string;
    assistant: string;
    context: string;
    returnToLatest: string;
    loadingContext: string;
    messageUnavailable: string;
    matchedMessage: string;
    earlier: string;
    later: string;
    untitled: string;
  };
  shortcuts: {
    searchActions: string;
    noResults: string;
    actions: string;
    keyboardShortcuts: string;
    keyboardShortcutsDescription: string;
    openCommandPalette: string;
    toggleSidebar: string;
  };

  // Settings
  settings: {
    title: string;
    description: string;
    models: {
      connectionSettings: string;
      importTitle: string;
      importDescription: string;
      savedConnection: string;
      newConnection: string;
      fetchModels: string;
      searchModels: string;
      selectVisible: string;
      clearSelection: string;
      alreadyConfigured: string;
      noCatalogResults: string;
      catalogTruncated: string;
      discovery_unsupported: string;
      discovery_failed: string;
      importUncertain: string;
      importStopped: string;
      stopImport: string;
      closeCatalog: string;
      catalogCount: (
        visible: number,
        total: number,
        selected: number,
      ) => string;
      testAndAdd: (count: number) => string;
      title: string;
      description: string;
      adminOnly: string;
      add: string;
      loading: string;
      failed: string;
      reload: string;
      empty: string;
      yaml: string;
      enabled: string;
      disabled: string;
      conflict: string;
      edit: string;
      enable: string;
      disable: string;
      formDescription: string;
      provider: string;
      name: string;
      displayName: string;
      endpoint: string;
      modelId: string;
      keepKey: string;
      optionalKey: string;
      clearKey: string;
      contextWindow: string;
      maxTokens: string;
      vision: string;
      cancel: string;
      test: string;
      working: string;
      save: string;
      saved: string;
      success: string;
      tool_call_missing: string;
      connection_failed: string;
      customProvider: string;
      apiKey: string;
      advanced: string;
      providerDefault: string;
      requiredKey: string;
      providerChanged: string;
      missing_api_key: string;
      authentication_failed: string;
      response_limit: string;
      revisionConflict: string;
      keyOrCapabilities: string;
      invalidModel: string;
    };
    users: {
      title: string;
      description: string;
      adminOnly: string;
      loading: string;
      failed: string;
      reload: string;
      empty: string;
      email: string;
      role: string;
      status: string;
      active: string;
      disabled: string;
      disable: string;
      enable: string;
      updateFailed: string;
    };
    sections: {
      models: string;
      users: string;
      account: string;
      appearance: string;
      channels: string;
      memory: string;
      subagents: string;
      notification: string;
      about: string;
    };
    memory: {
      title: string;
      description: string;
      empty: string;
      rawJson: string;
      exportButton: string;
      exportSuccess: string;
      importButton: string;
      importConfirmTitle: string;
      importConfirmDescription: string;
      importFileLabel: string;
      importInvalidFile: string;
      importSuccess: string;
      manualFactSource: string;
      addFact: string;
      addFactTitle: string;
      editFactTitle: string;
      addFactSuccess: string;
      editFactSuccess: string;
      clearAll: string;
      clearAllConfirmTitle: string;
      clearAllConfirmDescription: string;
      clearAllSuccess: string;
      factDeleteConfirmTitle: string;
      factDeleteConfirmDescription: string;
      factDeleteSuccess: string;
      factContentLabel: string;
      factCategoryLabel: string;
      factConfidenceLabel: string;
      factContentPlaceholder: string;
      factCategoryPlaceholder: string;
      factConfidenceHint: string;
      factSave: string;
      factValidationContent: string;
      factValidationConfidence: string;
      noFacts: string;
      summaryReadOnly: string;
      memoryFullyEmpty: string;
      factPreviewLabel: string;
      searchPlaceholder: string;
      filterAll: string;
      filterFacts: string;
      filterSummaries: string;
      noMatches: string;
      markdown: {
        overview: string;
        userContext: string;
        work: string;
        personal: string;
        topOfMind: string;
        cognitiveStyle: string;
        historyBackground: string;
        recentMonths: string;
        earlierContext: string;
        longTermBackground: string;
        updatedAt: string;
        facts: string;
        empty: string;
        table: {
          category: string;
          confidence: string;
          confidenceLevel: {
            veryHigh: string;
            high: string;
            normal: string;
            unknown: string;
          };
          content: string;
          source: string;
          unknown: string;
          createdAt: string;
          view: string;
        };
      };
    };
    appearance: {
      themeTitle: string;
      themeDescription: string;
      system: string;
      light: string;
      dark: string;
      systemDescription: string;
      lightDescription: string;
      darkDescription: string;
      languageTitle: string;
      languageDescription: string;
    };
    tools: {
      adminRequired: string;
      empty: string;
      addServer: string;
      addServerDescription: string;
      addServerPlaceholder: string;
      serverDefinitionLabel: string;
      definitionEmpty: string;
      definitionInvalidJson: string;
      definitionRootNotObject: string;
      definitionNoServers: string;
      definitionServerNotObject: string;
      editServer: string;
      editServerDescription: string;
      editSingleServer: string;
      editServerNameMismatch: string;
      serverAlreadyExists: string;
      removeServer: string;
      removeServerDescription: string;
      unnamedServer: string;
    };
    subagents: {
      title: string;
      description: string;
      executionNote: string;
      adminNote: string;
      create: string;
      empty: string;
      sourceBuiltin: string;
      sourceConfig: string;
      sourceManaged: string;
      conflict: string;
      overridden: string;
      createTitle: string;
      editTitle: string;
      name: string;
      nameHint: string;
      displayName: string;
      descriptionLabel: string;
      systemPrompt: string;
      model: string;
      inheritModel: string;
      tools: string;
      skills: string;
      listModeAll: string;
      listModeNone: string;
      listModeSelected: string;
      listNamesPlaceholder: string;
      maxTurns: string;
      timeout: string;
      created: string;
      saved: string;
      deleted: string;
      deleteConfirm: string;
      bindingTitle: string;
      bindingDescription: string;
      allAllowed: string;
      noneAllowed: string;
      selectedAllowed: string;
      missing: string;
    };
    channels: {
      title: string;
      description: string;
      disabled: string;
    };
    integrations: {
      title: string;
      description: string;
      refresh: string;
      install: string;
      reinstall: string;
      installing: string;
      ready: string;
      pending: string;
      available: string;
      unavailable: string;
      connected: string;
      loadFailed: string;
      adminRequired: string;
      lark: {
        title: string;
        description: string;
        skillPack: string;
        gatewayCli: string;
        auth: string;
        sandboxRuntime: string;
        sandboxRuntimeInitContainer: string;
        sandboxRuntimeBroker: string;
        sandboxRuntimeGatewayDownload: string;
        sandboxRuntimeNotReady: string;
        notInstalled: string;
        skillsInstalled: (installed: number, expected: number) => string;
        installedVersion: (version: string) => string;
        updateAvailable: (version: string) => string;
        runtimeVersionMismatch: string;
        authNotConfigured: string;
        authConfigured: string;
        authConfiguredFor: (user: string) => string;
        connect: string;
        authStarting: string;
        checkingConnection: string;
        connectedAction: string;
        requestPermissions: string;
        alreadyConnected: string;
        changeAppButton: string;
        changeAppTitle: string;
        changeAppDescription: string;
        changeAppIdLabel: string;
        changeAppSecretLabel: string;
        changeAppAuthResetNote: string;
        changeAppSubmit: string;
        changeAppReRegister: string;
        changeAppSwitched: string;
        brandFeishu: string;
        brandLark: string;
        connectionStarted: string;
        connectionReady: string;
        authStarted: string;
        authorizationStillPending: string;
        permissionTitle: string;
        permissionDescription: string;
        authDomains: Record<
          | "approval"
          | "apps"
          | "attendance"
          | "base"
          | "calendar"
          | "contact"
          | "docs"
          | "drive"
          | "event"
          | "im"
          | "mail"
          | "markdown"
          | "mindnotes"
          | "minutes"
          | "note"
          | "okr"
          | "sheets"
          | "slides"
          | "task"
          | "vc"
          | "wiki"
          | "all",
          { label: string; description: string }
        >;
        customScopeLabel: string;
        customScopePlaceholder: string;
        customScopeDescription: string;
        openConnectionLinkTitle: string;
        openConnectionLinkDescription: string;
        openAuthLinkTitle: string;
        openAuthLinkDescription: string;
        waitingAuthTitle: string;
        waitingAuthDescription: string;
        openAuthLink: string;
        copyAuthLink: string;
        completeAuth: string;
        continueAuth: string;
        preparingAuthorization: string;
        completingAuth: string;
        authExpiresIn: (seconds: number) => string;
        installingTitle: string;
        installingDescription: string;
        installNextTitle: string;
        installNextDescription: string;
        cliNextTitle: string;
        cliNextDescription: string;
        configuredTitle: string;
        configuredDescription: string;
        connectedTitle: string;
        connectedDescription: string;
        authNextTitle: string;
        authNextDescription: string;
      };
    };
    skills: {
      diagnosticsTitle: string;
      diagnosticsScope: string;
      diagnosticsInvalid: string;
      diagnosticsQuote: string;
      diagnosticsRefresh: string;
      diagnosticsRefreshing: string;
      diagnosticsFailed: string;
      diagnosticsReloadFailed: string;
      exportPrevious: string;
      exportNotices: Record<string, string>;
      exportSkill: string;
      exportTitle: string;
      exportDescription: string;
      exportLoading: string;
      exportFiles: string;
      exportDirectories: string;
      exportSize: string;
      exportContents: string;
      exportMore: string;
      exportRequirements: string;
      exportCompatibility: string;
      exportTools: string;
      exportSecrets: string;
      exportOptional: string;
      exportRequired: string;
      exportUndeclared: string;
      exportNone: string;
      exportScope: string;
      exportWarnings: string;
      exportWarningDescription: string;
      exportBlocked: string;
      exportDownload: string;
      exportDownloading: string;
      exportHandedOff: string;
      exportChanged: string;
      exportRefresh: string;
      exportFailed: string;
      exportBusy: string;
      exportTimeout: string;
      exportLimit: string;
      exportNotFound: string;
      createSkill: string;
      emptyTitle: string;
      emptyDescription: string;
      emptyButton: string;
      adminRequired: string;
      installAdminRequired: string;
      installFromFile: string;
      installingArchive: string;
      invalidArchive: string;
      archiveTooLarge: string;
      installFailed: string;
    };
    notification: {
      title: string;
      description: string;
      requestPermission: string;
      deniedHint: string;
      testButton: string;
      testTitle: string;
      testBody: string;
      notSupported: string;
      disableNotification: string;
      channels: {
        title: string;
        description: string;
        providers: {
          feishu: string;
          wecom: string;
          wechat: string;
          qq: string;
          dingtalk: string;
        };
        toggleLabel: (provider: string) => string;
        eventsTitle: string;
        eventsDescription: string;
        events: {
          run_completed: string;
          run_failed: string;
          human_input_requested: string;
        };
        eventToggleLabel: (event: string) => string;
        loading: string;
        saving: string;
        loadFailed: string;
        saveFailed: string;
        unavailable: string;
        empty: string;
        retry: string;
      };
    };
    account: {
      profileTitle: string;
      email: string;
      role: string;
      changePasswordTitle: string;
      changePasswordDescription: string;
      ssoProvider: string;
      ssoPasswordDescription: string;
      ssoPasswordMessage: string;
      currentPassword: string;
      newPassword: string;
      confirmNewPassword: string;
      passwordMismatch: string;
      passwordTooShort: string;
      passwordChangedSuccess: string;
      networkError: string;
      updating: string;
      updatePassword: string;
      signOut: string;
    };
    acknowledge: {
      emptyTitle: string;
      emptyDescription: string;
    };
  };

  // Login / Auth
  login: {
    signInTitle: string;
    createAccountTitle: string;
    email: string;
    emailPlaceholder: string;
    password: string;
    passwordPlaceholder: string;
    rememberMe: string;
    rememberMeDescription: string;
    pleaseWait: string;
    signIn: string;
    createAccount: string;
    createAdminAccount: string;
    adminSetupRequiredTitle: string;
    adminSetupRequiredDescription: string;
    orContinueWith: string;
    ssoHint: string;
    continueWith: (provider: string) => string;
    noAccountSignUp: string;
    haveAccountSignIn: string;
    backToHome: string;
    networkError: string;
    serviceUnavailableTitle: string;
    serviceUnavailableDescription: string;
    retry: string;
    authFailed: string;
    errors: {
      sso_failed: string;
      sso_cancelled: string;
      sso_account_exists: string;
      sso_not_allowed: string;
      account_disabled: string;
      invalid_email: string;
      password_too_short: string;
      registration_password_too_short: string;
    };
  };
}
