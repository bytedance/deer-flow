import {
  CompassIcon,
  GraduationCapIcon,
  ImageIcon,
  MicroscopeIcon,
  PenLineIcon,
  ShapesIcon,
  SparklesIcon,
  VideoIcon,
} from "lucide-react";

import { bundledCopy } from "@/core/extensions/documentation";

import type { Translations } from "./types";

export const trTR: Translations = {
  sharing: {
    title: "Konuşmayı paylaş",
    description:
      "Bağlantıya sahip herkes oturum açmadan bu anlık görüntüyü görebilir.",
    scope:
      "Görünür konuşma adımları ve sunulan çıktı dosyaları paylaşılır. Sonraki değişiklikler gizli kalır. Bağlantıyı iptal ederseniz erişim sona erer. Daha önce indirilen veya çalışma alanına kopyalanan içerikler alıcılarda kalır.",
    expiry: "Bağlantının geçerlilik süresi",
    hour: "1 saat",
    day: "1 gün",
    week: "7 gün",
    month: "30 gün",
    create: "Anlık görüntü bağlantısı oluştur",
    working: "İşleniyor…",
    link: "Bağlantıyı paylaş",
    copy: "Bağlantıyı kopyala",
    copied: "Kopyalandı",
    links: "Oluşturulan bağlantılar",
    noLinks: "Henüz paylaşım bağlantısı yok.",
    revoke: "İptal et",
    revoked: "İptal edildi",
    expired: "Süresi doldu",
    expires: "Son geçerlilik tarihi",
    loading: "Yükleniyor…",
    failed: "İstek tamamlanamadı. Tekrar deneyin.",
    unavailable: "Bu sunucuda paylaşım yapılamıyor.",
    conflict:
      "Paylaşmadan önce mevcut adımın bitmesini bekleyin. Adım bittiyse sayfayı yenileyin veya eski bir bağlantıyı iptal edip tekrar deneyin.",
    tooLarge: "Konuşma veya çıktıları paylaşım boyutu sınırını aşıyor.",
    readOnly: "Salt okunur anlık görüntü",
    fork: "Çalışma alanımda devam et",
    forking: "Kopyalanıyor…",
    missing:
      "Bu paylaşım bağlantısının süresi dolmuş, bağlantı iptal edilmiş veya kullanılamıyor.",
    retry: "Tekrar dene",
    artifacts: "Çıktılar",
    download: "İndir",
    preview: "Önizleme",
    close: "Önizlemeyi kapat",
    you: "Kullanıcı",
    assistant: "Asistan",
    tool: "Araç sonucu",
    noPreview: "Dosyayı açmak için indirin.",
    previewNote:
      "Statik önizleme. Etkileşimli içerik için dosyayı indirmeniz gerekebilir.",
    previewLimited:
      "Önizleme ilk 512 KiB ile sınırlıdır. Dosyanın tamamı için indirin.",
  },
  usage: {
    title: "Token kullanımı",
    description:
      "Girdi, çıktı ve önbellekten karşılanan token kullanımını görüntüleyin.",
    reportingNote:
      "Sağlayıcının bildirdiği kullanım gösterilir. Devam eden çalıştırmalar ve eksik raporlar nedeniyle veriler eksik olabilir. Önbellekten karşılanan tokenlar girdiye dahildir.",
    period: "Kullanım dönemi",
    last7Days: "Son 7 gün",
    last30Days: "Son 30 gün",
    refresh: "Yenile",
    tokens: "Toplam token",
    runs: "Çalıştırmalar",
    inputTokens: "Girdi tokenları",
    outputTokens: "Çıktı tokenları",
    cachedTokens: "Önbellekten karşılanan girdi tokenları",
    daily: "Günlük token kullanımı",
    dailyDetails: "Günlük ayrıntıları göster",
    models: "Modele göre kullanım",
    noUsage: "Bu dönemde kullanım kaydı yok.",
    unknown: "Bilinmiyor",
    timezoneNote:
      "Günlük toplamlar tarayıcınızın yerel saat dilimine göre hesaplanır.",
    date: "Tarih",
    model: "Model",
    noModels: "Bu dönemde model kullanımı kaydedilmemiş.",
    noRuns: "Bu filtreyle eşleşen çalıştırma yok.",
    recentRuns: "Son çalıştırmalar",
    recentRunsHint:
      "Yukarıdaki dönemden bağımsız olarak tüm tarihler en yeniden eskiye sıralanır.",
    status: "Çalıştırma durumu",
    allStatuses: "Tüm durumlar",
    pending: "Sırada",
    running: "Çalışıyor",
    success: "Tamamlandı",
    error: "Başarısız",
    timeout: "Zaman aşımına uğradı",
    interrupted: "Kesintiye uğradı",
    cancelled: "İptal edildi",
    unknownStatus: "Diğer durum",
    previous: "Önceki sayfa",
    next: "Sonraki sayfa",
    page: (page) => `Sayfa ${page}`,
    started: "Başlangıç",
    duration: "Süre",
    conversation: "Konuşma",
    untitled: "Başlıksız konuşma",
    details: "Hata ayrıntıları",
    loadFailed: "Kullanım verileri yüklenemedi. Tekrar deneyin.",
    retry: "Tekrar dene",
    forbidden: "Kullanımı ve çalıştırmaları görüntüleme yetkiniz yok.",
    unavailable: "Bu sunucuda kullanım raporları sunulmuyor.",
    databaseRequired:
      "Kullanım raporları için SQLite veya PostgreSQL veritabanı gerekir. Sorun sürerse yöneticinize başvurun.",
    staticUnavailable: "Statik demoda kullanım raporları sunulmuyor.",
    loading: "Kullanım verileri yükleniyor…",
  },
  // Locale meta
  locale: {
    localName: "Türkçe",
  },

  extensions: {
    title: "Eklentiler",
    navigation: "Eklentiler",
    search: "Ada veya amaca göre eklenti ara",
    loading: "Eklentiler yükleniyor…",
    pageLoading: "Eklenti yükleniyor…",
    unavailable: "Eklentiler kullanılamıyor.",
    retry: "Tekrar dene",
    reload: "Yeniden yükle",
    reloadAll: "Eklentileri yeniden yükle (sayfayı yenile)",
    all: "Tüm eklentiler",
    notInstalled: "Bu eklenti yüklü değil.",
    enabledManaged: "Etkin · Yöneticiniz tarafından yönetiliyor",
    disabledManaged: "Devre dışı · Yöneticiniz tarafından yönetiliyor",
    deploymentHint:
      "Arayüz ve tarayıcı özellikleri sayfayı yenilediğinizde güncellenir. Kurulum, etkinleştirme ve ayarlar dağıtım yapılandırmasından veya komut satırından yönetilir.",
    moduleUnavailable: "Sayfa modülü kullanılamıyor",
    noResults: "Eşleşen eklenti yok.",
    catalogEntry: "Katalog eklentisi",
    catalogHint:
      "Bu kayıt depodaki eklenti kataloğundan alınmıştır. Eklentinin kurulu ve etkin olup olmadığını sistem yöneticinize sorun.",
    installationGuide: "Kurulum kılavuzu",
    detail: {
      guide: "Kılavuzu oku",
      gettingStarted: "Başlayın",
      requirements: "Başlamadan önce",
      loaded: "Yüklendi",
      loadedHint:
        "Bu eklenti yüklendi. Başlamak için kullanım talimatlarını izleyin.",
      tools: "Kayıtlı araçlar",
      pages: "Çalışma alanı sayfaları",
      management: "Kullanım ve yönetim",
      readyHint:
        "Yöneticiniz bu eklentiyi etkinleştirdi. Eklenti kullanıma hazır.",
      disabledHint:
        "Bu eklenti devre dışı. Yöneticinizden etkinleştirmesini isteyin.",
      failedHint:
        "Eklenti sayfası yüklenemedi. Tekrar denemek için eklentileri yenileyin.",
      noPageHint:
        "Bu eklentinin ayrı bir sayfası yok. Konuşmalarda veya görevlerde nasıl kullanılacağını öğrenmek için kılavuza bakın.",
      guideHint:
        "Bu eklentinin DeerFlow’a neler kattığını ve nasıl kullanıldığını öğrenmek için kılavuzu okuyun.",
      technicalDetails: "Teknik ayrıntılar",
      category: "Kategori",
      package: "Paket",
      namespace: "Eklenti kimliği",
      refresh: "Eklentileri yenile",
      refreshHint:
        "Yöneticiniz bir eklentiyi güncelledikten sonra sayfayı yenileyin.",
    },
    directory: {
      allCategories: "Tüm kategoriler",
      installed: "Kurulu",
      installedTitle: "Bu çalışma alanında kurulu",
      installedHint:
        "Yöneticinizin bu sisteme kurduğu etkin, devre dışı ve yüklenemeyen eklentiler.",
      installedEmpty:
        "Bu sistemde henüz eklenti kurulu değil. Aşağıdaki kataloğa göz atın veya yöneticinizden bir eklenti yapılandırmasını isteyin.",
      installedFilteredEmpty: "Bu filtreyle eşleşen kurulu eklenti yok.",
      catalogTitle: "Eklenti kataloğu",
      catalogHint:
        "Depodaki eklentiler kullanım alanına göre gruplandırılır. Yöneticinizden bunları kurup etkinleştirmesini isteyin.",
      examplesTitle: "Geliştirici örnekleri ve demolar",
      examplesHint:
        "Eklenti geliştiricileri için örnek paketler ve yapay verilerle çalışan demolar. Üretim verilerine bağlı değildir.",
      openAction: "Aç",
      categories: {
        orchestration: "Koordinasyon",
        knowledge: "Bilgi ve arama",
        workspace: "Çalışma alanı ve içerik",
        governance: "Çalışma ortamı ve yönetişim",
        examples: "Örnekler",
        other: "Diğer",
      },
      hints: {
        orchestration: "Çoklu ajan iş birliği ve incelenebilir iş akışları",
        knowledge: "Harici bilgi tabanları, alanlar ve belge aktarımı",
        workspace:
          "Dosya önizlemeleri, konuşma arama, yer imleri, yazma ve etiketleme araçları",
        governance:
          "Çalıştırma analizi, bağlam budama, içerik tarama ve beceri yönetimi",
        other: "Kategorisi belirtilmeyen eklentiler",
      },
    },
    catalog: {
      officePreview: bundledCopy("deerflow-extension-office-preview", "tr-TR"),
      workspaceSearch: bundledCopy(
        "deerflow-extension-workspace-search",
        "tr-TR",
      ),
      agentTeams: bundledCopy("deerflow-extension-agent-teams", "tr-TR"),
      bookmarks: bundledCopy("deerflow-extension-bookmarks", "tr-TR"),
      context: bundledCopy("deerflow-extension-jev-context", "tr-TR"),
      classify: bundledCopy("deerflow-extension-jev-classify", "tr-TR"),
      screening: bundledCopy("deerflow-extension-jev-screening", "tr-TR"),
      workflows: bundledCopy("deerflow-extension-workflows", "tr-TR"),
      reportSections: bundledCopy(
        "deerflow-extension-report-sections",
        "tr-TR",
      ),
      retrieval: bundledCopy("deerflow-extension-retrieval", "tr-TR"),
      knowledge: bundledCopy("deerflow-extension-knowledge", "tr-TR"),
      knowledgeManagement: bundledCopy(
        "deerflow-extension-knowledge-management",
        "tr-TR",
      ),
      knowledgePlatform: bundledCopy(
        "deerflow-extension-knowledge-platform",
        "tr-TR",
      ),
      knowledgeCenter: bundledCopy(
        "deerflow-extension-knowledge-center",
        "tr-TR",
      ),
      skillEvolution: bundledCopy(
        "deerflow-extension-skill-evolution",
        "tr-TR",
      ),
      lightrag: bundledCopy("deerflow-extension-lightrag", "tr-TR"),
      runPostmortem: bundledCopy("deerflow-extension-run-postmortem", "tr-TR"),
      weknora: bundledCopy("deerflow-extension-weknora", "tr-TR"),
      example: bundledCopy("deerflow-extension-example", "tr-TR"),
    },
    pageUnavailable: "Eklenti sayfası kullanılamıyor",
    pageUnavailableHint:
      "Bu sayfa kayıtlı değil veya eklentisi devre dışı ya da kullanılamıyor.",
    viewAll: "Eklentileri görüntüle",
    viewFailed:
      "Eklenti görünümü kullanılamıyor. Tekrar denemek için yeniden yükleyin.",
    actionFailed: "Eklenti işlemi kullanılamıyor. Tekrar deneyin.",
    view: (name) => `${name} öğesini görüntüle`,
    open: (name) => `${name} öğesini aç`,
  },

  capabilities: {
    toolsAndIntegrations: "Araçlar ve entegrasyonlar",
    mcpConnections: {
      title: "MCP bağlantılarım",
      action: (action, name) => `${name} · ${action}`,
      disconnect: "Bağlantıyı kes",
      reconnect: "Yeniden bağlan",
      actionFailed: "Bağlantı değiştirilemedi. Tekrar deneyin.",
      loadFailed: "MCP bağlantılarınız yüklenemedi.",
      status: {
        disconnected: "Bağlı değil",
        connected: "Bağlı",
        reconnect_required: "Bu sunucuyu kullanmak için yeniden bağlanın.",
        removed: "Bu sunucuda kullanıcı yetkilendirmesi artık etkin değil.",
        unavailable: "Bağlantı kullanılamıyor. Yöneticinize başvurun.",
      },
    },
    icon: {
      title: "Eklenti simgesi",
      upload: "Eklenti simgesi yükle",
      change: "Görsel seç",
      reset: "Varsayılana dön",
      hint: "PNG, JPG veya WebP · en fazla 2 MB. Değişiklikler kaydettiğinizde uygulanır.",
      singleServer: "Simge yüklemek için eklentileri tek tek ekleyin.",
      errors: {
        type: "PNG, JPG veya WebP biçiminde bir görsel seçin.",
        size: "Görsel en fazla 2 MB olabilir.",
        invalid:
          "Görsel okunamıyor. En fazla 16 megapiksel boyutunda geçerli bir görsel seçin.",
      },
    },
    directory: {
      categories: {
        office: "Ofis ve iş birliği",
        knowledge: "Belgeler ve bilgi",
        research: "Arama ve araştırma",
        business: "İş ve veri",
        development: "Geliştirme ve operasyon",
        custom: "Özel eklentiler",
      },
      hints: {
        office: "Ekibinizin eşgüdüm içinde çalışmasını sağlayın",
        knowledge: "Şirket bilgilerini erişilebilir kılın",
        research: "Kaynak bulun ve sonuçlar çıkarın",
        business: "Her kararda işinizin koşullarını dikkate alın",
        development: "Ekibinizin kullandığı geliştirme araçlarını bağlayın",
        custom: "Yapılandırdığınız MCP sunucuları",
      },
      connected: "Bağlı",
      native: "Yerleşik destek",
      guide: "Kurulum kılavuzu",
      candidate: "Önerilen",
      view: "Görüntüle",
      allCategories: "Tüm kategoriler",
      source: "Kurulum belgelerini aç",
      setup: "Nasıl bağlanılır?",
      notice:
        "Ekibinize uygun entegrasyonları keşfedin. İhtiyaç duyduğunuzda hesapları bağlayıp erişimi yapılandırın.",
      configured: "Yapılandırıldı",
      nativeHint: "DeerFlow destekliyor · dağıtım ayarı gerekiyor",
      guideHint: "Kurulum bilgileri · bağlı değil",
      unknownStatus: "Durum alınamadı",
      notConnected: "Bağlı değil",
    },
    integrationSkills: "Eklentilerden",
    sharedSkills: "Paylaşılan beceriler",
    title: "Yetenek merkezi",
    description:
      "DeerFlow’u çalışma şeklinize uyarlamak için araç ve beceri ekleyin.",
    plugins: "Eklentiler",
    skills: "Beceriler",
    searchPlugins: "Ada veya amaca göre eklenti ara",
    searchSkills: "Ada veya amaca göre beceri ara",
    allPlugins: "Tüm eklentiler",
    installed: "Kurulu",
    enabled: "Etkin",
    disabled: "Devre dışı",
    configure: "Yapılandır",
    details: "Ayrıntıları göster",
    addPlugin: "MCP eklentisi ekle",
    builtin: "Yerleşik",
    community: "Topluluk",
    custom: "Becerilerim",
    allSkills: "Tüm beceriler",
    availablePlugins: "Kullanılabilir eklentiler",
    availableSkills: "Kullanılabilir beceriler",
    pluginHint:
      "Ajanınızın bilgiye erişip işlerinizi yapabilmesi için günlük uygulamalarınızı bağlayın.",
    skillHint:
      "İşe yarayan yöntemleri her konuşmada kullanabileceğiniz becerilere dönüştürün.",
    noResults: "Eşleşme bulunamadı",
    larkName: "Lark / Feishu",
    larkDescription:
      "Konuşmalarınızda belgeler, mesajlar, takvimler ve çok boyutlu tablolarla çalışın.",
    larkTag: "İş birliği",
    connect: "Bağlan",
    notInstalled: "Kurulu değil",
    mcpDescription:
      "Ajanınızın bu eklentinin araçlarını kullanmasına izin verin.",
    mcpLabel: "MCP eklentisi",
    pluginSettings: "Eklenti ayarları",
    communityTitle: "Topluluktan beceri ekle",
    communityDescription:
      "Becerilerim bölümünde yönetip kullanmak için bir .skill dosyası içe aktarın.",
    skillEnabled: "Beceriyi etkinleştir",
    manage: "Yönet",
  },

  // Common
  common: {
    home: "Ana sayfa",
    settings: "Ayarlar",
    delete: "Sil",
    edit: "Düzenle",
    rename: "Yeniden adlandır",
    renameFailed: "Konuşma yeniden adlandırılamadı.",
    share: "Paylaş",
    openInNewWindow: "Yeni pencerede aç",
    close: "Kapat",
    more: "Diğer",
    search: "Ara",
    loadMore: "Daha fazla yükle",
    scrollToBottom: "En alta kaydır",
    showingOf: (loaded, total) =>
      `${total} öğeden ${loaded} tanesi gösteriliyor`,
    download: "İndir",
    thinking: "Düşünüyor",
    artifacts: "Çıktılar",
    public: "Herkese açık",
    custom: "Özel",
    notAvailableInDemoMode: "Demo modunda kullanılamıyor",
    loading: "Yükleniyor…",
    error: "Hata:",
    version: "Sürüm",
    lastUpdated: "Son güncelleme",
    code: "Kod",
    preview: "Önizleme",
    cancel: "İptal",
    save: "Kaydet",
    install: "Kur",
    create: "Oluştur",
    import: "İçe aktar",
    export: "Dışa aktar",
    exportAsMarkdown: "Markdown olarak dışa aktar",
    exportAsJSON: "JSON olarak dışa aktar",
    exportSuccess: "Konuşma dışa aktarıldı",
    exportFailed: "Konuşma dışa aktarılamadı.",
    regenerate: "Yeniden oluştur",
    editAndRerun: "Düzenle ve yeniden çalıştır",
    updateAndRerun: "Güncelle ve yeniden çalıştır",
    editRerunWarning:
      "Yeniden çalıştırma yalnızca konuşmayı önceki durumuna getirir. Dosya ve bellek değişiklikleri ile harici işlemler geri alınmaz.",
    branch: "Konuşmayı dallandır",
    showArtifacts: "Bu konuşmanın çıktılarını göster",
    browser: "Tarayıcı",
    showBrowser: "Tarayıcı panelini aç",
  },

  browserStream: {
    connecting: "Bağlanıyor…",
    disconnected: "Bağlantı kesildi",
    handshakeTimeout:
      "Canlı tarayıcı bağlantısı zaman aşımına uğradı. Ağınızı veya proxy ayarlarınızı kontrol edip Canlı modunu kapatıp açın.",
    connectionFailed:
      "Canlı tarayıcı bağlantısı kurulamadı veya kapandı. Bağlantınızı ve erişim izinlerini kontrol edip Canlı modunu kapatıp açın.",
  },

  skillUsage: {
    used: "Kullanılan beceriler",
    title: "Beceriler",
    name: "Ad",
    description: "Açıklama",
    builtIn: "Yerleşik",
    custom: "Özel",
    integration: "Entegrasyon",
    legacy: "Eski sürüm",
    copy: "Beceri anlık görüntüsünü kopyala",
    partial:
      "Bu görüntü, çalıştırma sırasında yüklenen beceri talimatlarının bir bölümünü içerir.",
  },

  runDuration: {
    reasoning: "Akıl yürütme",
    working: "İşleniyor…",
    completedIn: (duration) => `${duration} sürdü`,
    description:
      "Modelin akıl yürütmesi, araç çağrıları ve bekleme dahil toplam görev süresi.",
    lessThanSecond: "<1 sn",
    hours: (value) => `${value} sa`,
    minutes: (value) => `${value} dk`,
    seconds: (value) => `${value} sn`,
    separator: " ",
  },

  // Home
  home: {
    docs: "Belgeler",
    blog: "Blog",
    searchDocs: "Belgelerde ara…",
    searchDocsLabel: "Belgelerde ara",
    searchNoResults: "Sonuç yok. Daha az veya farklı kelime deneyin.",
    searchLoadFailed: "Şu anda arama yapılamıyor.",
    searchLoading: "Yükleniyor…",
  },

  // Welcome
  welcome: {
    greeting: "Tekrar merhaba!",
    description:
      "Açık kaynaklı süper ajan 🦌 DeerFlow’a hoş geldiniz. Yerleşik ve özel becerilerle web’de arama yapabilir, verileri analiz edebilir, sunumlar ve web sayfaları oluşturabilir, daha pek çok işi tamamlayabilirsiniz.",

    createYourOwnSkill: "Kendi becerinizi oluşturun",
    createYourOwnSkillDescription:
      "Kendi becerinizi oluşturarak DeerFlow’un olanaklarını genişletin. Özel becerilerle web’de arama yapabilir, verileri analiz edebilir, sunumlar ve web sayfaları oluşturabilir, daha pek çok işi tamamlayabilirsiniz.",
  },

  // Clipboard
  clipboard: {
    copyToClipboard: "Panoya kopyala",
    copiedToClipboard: "Panoya kopyalandı",
    failedToCopyToClipboard: "Panoya kopyalanamadı",
    linkCopied: "Bağlantı panoya kopyalandı",
  },

  artifactSelection: {
    rewrite: "Seçimi yeniden yaz",
    instructions:
      "Değişikliği açıklayıp “Seçimi yeniden yaz”ı seçin. Normal bir soru sormak için “Gönder”i kullanın.",
    exactRequired:
      "Yeniden yazılacak aralığı tam olarak seçmek için kaynak görünümüne geçin.",
    review: "Değişikliği incele",
    original: "Seçilen metin",
    replacement: "Yeni metin",
    apply: "Taslağa uygula",
    applied: "Seçilen metin taslakta değiştirildi. Çıktıyı inceleyip kaydedin.",
    changed: "Dosya veya taslak değişti. Metni tekrar seçin.",
    limit: "En fazla 12.000 karakter seçin.",
  },

  artifactEditing: {
    unsaved: "Kaydedilmedi",
    saving: "Kaydediliyor…",
    saved: "Çıktı kaydedildi",
    exit: "Düzenlemeden çık",
    discard: "Değişiklikleri at",
    discardChanges: "Bu çıktıdaki kaydedilmemiş değişiklikler atılsın mı?",
    conflict:
      "Düzenlemeye başladıktan sonra çıktı değişti. Kaydetmeden önce taslağınızı atıp çıktıyı yeniden yükleyin.",
    conflictShort: "Başka bir yerde değiştirildi",
    runInProgress: "Kaydetmeden önce ajanın işini bitirmesini bekleyin.",
    saveFailed: "Çıktı kaydedilemedi",
  },

  artifactPreview: {
    preparingDownload: "İndirme hazırlanıyor…",
    retryDownload: "İndirmeyi tekrar dene",
    downloadFailed: "İndirme başarısız oldu. Tekrar deneyin.",
    downloadRequested: "Tarayıcının indirme listesine gönderildi",
    retry: "Önizlemeyi tekrar dene",
    unavailable:
      "Bu biçim için önizleme yok. Görüntülemek için özgün dosyayı indirin.",
    loadingPreview: "Önizleme hazırlanıyor…",
    resourcesUnavailable:
      "Bazı önizleme kaynakları yüklenemedi. İçeriğin tamamı için kaynağı görüntüleyin veya dosyaları indirin.",
    limited: (previewSize, totalSize) =>
      totalSize
        ? `Toplam ${totalSize} verinin ilk ${previewSize} bölümü gösteriliyor.`
        : `İlk ${previewSize} gösteriliyor.`,
    loadFullFile: "Dosyanın tamamını yükle",
    loadingFullFile: "Dosyanın tamamı yükleniyor…",
    previewFailed: "Dosya önizlenemedi. Yine de indirebilirsiniz.",
    viewSource: "Kaynağı görüntüle",
    missingTarget: "Bu bağlantıda gösterilecek çıktı belirtilmemiş.",
  },

  artifactTable: {
    title: "Tablo önizlemesi",
    header: "İlk satırı başlık olarak kullan",
    column: (index) => `Sütun ${index}`,
    total: (count) => `${count} satır`,
    sample: (count) => `İlk ${count} satırın önizlemesi`,
    range: (start, end, limited) =>
      `${start}–${end}${limited ? " (önizleme)" : ""}`,
    columnsLimited: "Önizlemenin ilk 50 sütunu gösteriliyor.",
    uneven: "Bazı satırlarda alan sayısı farklı. Eksik alanlar işaretlendi.",
    empty: "Bu dosya boş.",
    incomplete:
      "Bu önizlemeye tam bir kayıt sığmıyor. Kaynağı görüntüleyin veya dosyayı indirin.",
    failed:
      "Bu tablo güvenilir biçimde önizlenemiyor. Kaynağı görüntüleyin veya dosyayı indirin.",
    retry: "Önizlemeyi tekrar dene",
    previous: "Önceki sayfa",
    next: "Sonraki sayfa",
    cell: (row, column) => `Hücreyi göster: satır ${row}, sütun ${column}`,
    cellValue: "Hücre değeri",
    missing: "Eksik",
    savedVersion: "Kayıtlı dosyayı açar veya indirir. Taslağınız kaydedilmedi.",
  },

  artifactArchive: {
    downloadCurrent: (count) => `Güncel sürümleri indir (${count} dosya)`,
    currentVersionNotice:
      "Dosya listesi bu yanıttan alınmıştır. Güncel sürümler gösterildiği için içerik değişmiş olabilir.",
    downloadFailed: "Çıktı arşivi indirilemedi.",
  },

  modelPicker: {
    delegate: "Bu görevi devret",
    mainTask: "Ana görevde yalnızca bu tur",
    conversationDefault: "Konuşma varsayılanı",
    choose: "Model seçin",
    scopeQuestion: "Bu seçim nerede uygulansın?",
    missingModel: (query) =>
      `“${query}” ile eşleşen bir model yok. Yapılandırılmış bir ad girin veya iptal edin.`,
    ambiguousModel: (query) => `“${query}” ile hangi modeli kastediyorsunuz?`,
    waitForChoice: "Seçiminiz bekleniyor. Diğer konuşmalar değişmez.",
    cancel: "İşlemi iptal et",
    unclear: "Model hâlâ belirsiz. Lütfen başka şekilde ifade edin.",
    checkFailed: "Model seçimi kontrol edilemedi. Tekrar deneyin.",
    disabledSubtasks:
      "Alt görevler devre dışı. Önce Ultra modunu etkinleştirin.",
    storageFailed:
      "Konuşmanın varsayılan modeli kaydedilemedi. Tarayıcının depolama izinlerini kontrol edin.",
    missingTask: "Bu modelle çalıştırılacak görevi belirtin.",
    savedDefault: "Konuşmanın varsayılan modeli kaydedildi.",
    task: "Bu alt görev",
    turn: "Yalnızca bu tur",
    search: "Model ara…",
    provider: "Sağlayıcı",
    allProviders: "Tüm sağlayıcılar",
    noResults: "Eşleşen model yok",
    recent: "Son kullanılanlar",

    title: "Model seçin",
    favorites: "Favoriler",
    otherModels: "Diğer modeller",
    noModels: "Kullanılabilir model yok",
    favoriteModel: (displayName, name) =>
      `${displayName} (${name}) modelini favorilere ekle`,
    sessionOnly: "Favoriler yalnızca bu oturum için saklanır.",
  },

  // Citations
  citations: {
    viewKnowledgeSource: (title: string) => `Kaynağı göster: ${title}`,
    sourcePages: (pages: string) => `Sayfalar: ${pages}`,
    retrievedExcerpt:
      "Bu bilgiler yanıt araştırılırken kaydedildi. Kaynak belge daha sonra değişmiş olabilir.",
    excerptTruncated: "Bu alıntı veri alma sınırına uyması için kısaltıldı.",
    sourceUnavailable: "Yüklenen konuşmada kaynak bilgisi yok.",
    knowledgeSourcesSummary: (count: number) => `${count} bilgi kaynağı`,
    sourcesSummary: (count) => `${count} kaynak kullanıldı`,
    citeCount: (count) => `${count} atıf`,
    copyReference: (title) => `${title} referansını kopyala`,
    copiedReference: (title) => `${title} referansı kopyalandı`,
  },

  // Workspace Changes
  workspaceChanges: {
    title: "Çalışma alanındaki değişiklikler",
    editedTitle: (count) => `${count} dosya düzenlendi`,
    badge: (count, additions, deletions) =>
      `${count} dosya değişti +${additions} -${deletions}`,
    viewChanges: "Değişiklikleri görüntüle",
    created: "Oluşturuldu",
    modified: "Değiştirildi",
    deleted: "Silindi",
    openFile: "Dosyayı aç",
    loading: "Çalışma alanındaki değişiklikler yükleniyor…",
    noChanges: "Çalışma alanında değişiklik kaydedilmemiş.",
    diffUnavailable: "Farklar gösterilemiyor",
    binaryUnavailable: "İkili dosya. Farklar gösterilemiyor.",
    largeUnavailable: "Dosya büyük olduğu için farklar atlandı.",
    sensitiveUnavailable: "Hassas dosya yolu. İçerik gizlendi.",
    truncatedUnavailable: "Çok fazla değişiklik olduğu için farklar atlandı.",
    symlinkUnavailable: "Sembolik bağlantı değişti. Farklar gösterilemiyor.",
    truncatedSummary: "Bazı değişiklikler kısaltıldı.",
  },

  // Input Box
  inputBox: {
    mentionPicker: "Referans ekle",
    mentionSearch:
      "Becerilerde, çalışanlarda, proje dosyalarında, konuşmalarda ve eklentilerde ara",
    mentionSkills: "Beceriler",
    mentionFiles: "Proje dosyaları",
    mentionWorkers: "Arka plan çalışanları",
    mentionWorkersLimit: "En fazla 8 çalışan referansı seçin.",
    referencedWorkers: "Referans verilen çalışanlar",
    reselectEditedWorkers:
      "Kalan etiketlerin hangi çalışanları belirttiğini seçin.",
    removeEditedWorker: (name) => `${name} referansını kaldır`,
    addEditedWorker: (name) => `${name} öğesine referans ver`,
    addEditedWorkerAt: (name, occurrence) =>
      `${occurrence}. etikette ${name} öğesine referans ver`,
    keepWorkerMentionsAsText: "Eşleştirilmemiş etiketleri metin olarak bırak",
    mentionExtensions: "Eklentiler",
    mentionExtensionsLimit: "En fazla 16 eklenti referansı seçin.",
    mentionConversations: "Konuşmalar",
    mentionUpload: "Dosya yükle",
    mentionEmpty: "Yüklenen sonuçlarda eşleşen referans yok",
    mentionLoadMore: "Daha fazla yükle",
    mentionLoading: "Referanslar yükleniyor…",
    mentionFailed: "Referanslar yüklenemedi. Tekrar deneyin.",
    mentionRetry: "Tekrar dene",
    mentionAttaching: "Dosya ekleniyor…",
    mentionAttachFailed: "Dosya eklenemedi. Tekrar deneyin.",
    mentionMultipleSkills:
      "Mesaj başına en fazla 16 beceri seçin. Bir beceriyi kaldırmak için tekrar seçin.",
    mentionNoProject:
      "Proje belgelerine referans vermek için proje sohbeti açın.",
    mentionUnavailable: "Dosya kullanılamıyor",
    mentionClose: "Referansları kapat",

    placeholder: "Bugün size nasıl yardımcı olabilirim?",
    disclaimer: "DeerFlow bir yapay zekâdır ve hata yapabilir",
    createSkillPrompt:
      "Yeni bir beceriyi `skill-creator` ile adım adım oluşturacağız. Önce bu becerinin ne yapmasını istediğinizi anlatır mısınız?",
    addAttachments: "Ek ekle",
    referenceConversations: "Konuşmaya referans ver",
    referenceConversationsSearch: "Konuşmalarda ara",
    referenceConversationsEmpty: "Konuşma bulunamadı",
    referenceConversationsLimit: (max: number) =>
      `Mesaj başına en fazla ${max} konuşma`,
    referenceConversationsRemove: (title: string) =>
      `${title} referansını kaldır`,
    referencedConversations: "Referans verilen konuşmalar",
    removeProjectAttachment: "Ekli belgeyi kaldır",
    inputPolish: "Metni iyileştir",
    inputPolishing: "Metin iyileştiriliyor…",
    inputPolishNoChanges: "Bu metin zaten açık.",
    inputPolishFailed: "Metin iyileştirilemedi.",
    inputPolishReferenceMismatch:
      "Seçili referanslar iyileştirilen metinle eşleştirilemedi.",
    inputPolishUndo: "İyileştirmeyi geri al",
    inputPolishCancel: "İyileştirmeyi iptal et",
    voiceInputStartLabel: "Sesle yaz",
    voiceInputStopLabel: "Sesli girişi durdur",
    voiceInputStart:
      "Ses kaydı alıp yapılandırılmış konuşmayı metne dönüştürme hizmetine gönderin.",
    voiceInputStop: "Sesli girişi durdur",
    voiceInputListening:
      "Kaydediliyor… Metni incelemek veya iyileştirmek için kaydı bitirin.",
    voiceInputStarting: "Mikrofon bekleniyor…",
    voiceInputFinishing: "Ses metne dönüştürülüyor…",
    voiceInputCancel: "Sesli girişi iptal et",
    voiceInputUnsupported:
      "Kayıt için HTTPS (veya localhost) ve mikrofonla kaydı destekleyen bir tarayıcı gerekir.",
    voiceInputPermissionDenied:
      "Mikrofon erişimi reddedildi. Erişime izin verip tekrar deneyin.",
    voiceInputMicrophoneUnavailable:
      "Mikrofon bulunamadı. Giriş aygıtınızı kontrol edip tekrar deneyin.",
    voiceInputTooLarge:
      "Kayıt boyut sınırını aşıyor. Daha kısa bir kayıt deneyin.",
    voiceInputUnavailable: "Sesli giriş artık etkin değil. Taslağınız korundu.",
    voiceInputNoSpeech: "Konuşma algılanmadı. Tekrar deneyin.",
    voiceInputFailed: "Sesli giriş başarısız oldu. Tekrar deneyin.",
    mode: "Mod",
    flashMode: "Flash",
    flashModeDescription: "Hızlı ve verimli, doğruluk sınırlı olabilir",
    reasoningMode: "Akıl yürütme",
    reasoningModeDescription:
      "Harekete geçmeden önce düşünür, hız ile doğruluğu dengeler",
    proMode: "Pro",
    proModeDescription:
      "Akıl yürütür, planlar ve uygular. Daha doğru sonuçlar için daha uzun sürebilir",
    ultraMode: "Ultra",
    ultraModeDescription:
      "İşi alt ajanlara bölen Pro modu. Karmaşık, çok adımlı görevler için idealdir",
    reasoningEffort: "Akıl yürütme düzeyi",
    reasoningEffortMinimal: "En düşük",
    reasoningEffortMinimalDescription: "Bilgi alma ve doğrudan yanıt",
    reasoningEffortLow: "Düşük",
    reasoningEffortLowDescription: "Basit mantık kontrolü ve yüzeysel çıkarım",
    reasoningEffortMedium: "Orta",
    reasoningEffortMediumDescription:
      "Çok katmanlı mantık analizi ve temel doğrulama",
    reasoningEffortHigh: "Yüksek",
    reasoningEffortHighDescription:
      "Kapsamlı çıkarım, birden çok yolla doğrulama ve geriye dönük kontrol",
    reasoningEffortXhigh: "Çok yüksek",
    reasoningEffortXhighDescription:
      "Yüksek düzeyin ötesinde çıkarım. En yavaş ve en kapsamlı seçenek",
    reasoningEffortMax: "En yüksek",
    reasoningEffortMaxDescription:
      "Sağlayıcının sunduğu en geniş akıl yürütme bütçesi",
    surpriseMe: "Sürpriz",
    surpriseMePrompt: "Beni şaşırt",
    followupLoading: "Devam soruları oluşturuluyor…",
    followupConfirmTitle: "Bu öneri gönderilsin mi?",
    followupConfirmDescription:
      "Giriş alanında zaten metin var. Nasıl göndereceğinizi seçin.",
    followupConfirmAppend: "Sona ekle ve gönder",
    followupConfirmReplace: "Değiştir ve gönder",
    suggestionPlaceholderRequired:
      "Göndermeden önce önerideki yer tutucuyu değiştirin.",
    goalCommandDescription: "Etkin hedefi belirle, göster veya temizle",
    compactCommandDescription:
      "Sohbetin tamamını görünür tutarak önceki bağlamı sıkıştır",
    goalLabel: "Hedef",
    goalContinuing: "Devam ediliyor {count}/{max}",
    goalContinuationTooltip:
      "Hedefe ulaşmak için {count}/{max} kez otomatik devam edildi. Sınıra ulaşıldığında durur.",
    goalSet: "Hedef belirlendi.",
    goalCleared: "Hedef temizlendi.",
    goalNone: "Etkin hedef yok.",
    goalActive: "Etkin hedef: {goal}",
    goalFailed: "Hedef komutu başarısız oldu.",
    goalTooLong: "Hedef çok uzun. {max} karakterden kısa tutun.",
    goalLengthCounter: "Hedef uzunluğu: {length}/{max} karakter",
    goalBar: {
      regionLabel: "Hedef durumu",
      inProgress: "Devam ediyor",
      stopped: "Durduruldu",
      waitingForYou: "Sizi bekliyor",
      waiting: "Bekliyor",
      paused: "Duraklatıldı",
      waitingApproval: "Onay bekliyor",
      autoContinuedOnce: "Bir kez otomatik devam edildi",
      autoContinuedMany: "{count} kez otomatik devam edildi",
      details: "Ayrıntılar",
      hideDetails: "Ayrıntıları gizle",
      noteLabel: "Hedef denetleyicisinin notu",
      codeLabel: "Durma kodu",
      assumptionTooltip:
        "Ajan, hedefte belirtilmeyen bir ayrıntıyı tamamladı ve bunu yanıtında belirtti. Yukarıdaki yanıtı kontrol edin.",
      announce: "{status}: {detail}",
      editLocked:
        "Hedef belirliyken düzenleme kapalıdır. Düzenlemek için /goal clear komutunu çalıştırın.",
      busy: "Bu sohbette bir işlem sürüyor. Bittiğinde tekrar deneyin.",
      next: {
        limit:
          "Devam sınırına ulaşıldı · {count}/{max}. Otomatik devam edilmeyecek. Devam etmek için yanıt verin veya sayacı sıfırlamak için /goal <koşul> ile hedefi yeniden belirleyin. Bu işlem yeni bir çalıştırma da başlatır.",
        autoOff:
          "Hedefe henüz ulaşılmadı. Bu hedef için otomatik devam kapalı. Devam etmek için yanıt verin.",
        noProgress:
          "Son iki adım arasında ilerleme olmadı. Eksikleri yazın veya /goal ile hedefi yeniden ifade edin.",
        tokenCapped:
          "Token bütçesi doldu. Devam etmek için mesaj gönderin. Yeni çalıştırma yeni bir bütçeyle başlar.",
        loopCapped:
          "Tekrarlanan araç çağrıları nedeniyle işlem güvenlik amacıyla durduruldu. Yaklaşımı değiştirip yeni bir mesaj gönderin. Hedefiniz etkin kalır.",
        recursionCapped:
          "Çalıştırma tamamlanmadan adım sınırına ulaşıldı. Devam etmek için yeni bir mesaj gönderin. Hedefiniz etkin kalır.",
        missingEvidence:
          "Hedefi doğrulamak için kanıt eksik. Ajandan sonucu göstermesini veya eksikleri açıklamasını isteyin. Hedef artık geçerli değilse /goal clear komutunu çalıştırın.",
        runFailed:
          "Hedef denetimi işin tamamlanmadığını gösteriyor. Yanıttaki hataları kontrol edip tekrar denemek için mesaj gönderin.",
        needsInputCard: "Devam etmek için yukarıdaki soruyu yanıtlayın.",
        needsInputReply: "Devam etmek için eksik ayrıntıları gönderin.",
        needsApproval: "Devam etmek için yukarıdaki araç onayını inceleyin.",
        needsApprovalReload:
          "Onay ayrıntıları yüklenemedi. Tekrar denemek için yukarıdaki hata panelini kullanın.",
        external:
          "Hedef için dışarıdan bir işlem bekleniyor. Hazır olduğunda mesaj gönderin.",
        unchecked:
          "{reason}. Bir sonraki mesajınızdan sonra tekrar kontrol edilecek.",
        unknown: "Devam etmek için mesaj gönderin.",
        paused:
          "Otomatik devam sayısı {count}/{max}. Hedef doğrulanmadan çalıştırma sona erdi. Tekrar kontrol etmek için mesaj gönderin.",
      },
      uncheckedReasons: {
        evaluatorFailed: "Çalıştırmada sorun olmayabilir",
        noDurableEndOfTurn: "Son yanıt kaydedilmedi",
        threadChanged: "Kontrol sırasında sohbet değişti",
      },
    },
    compactSuccess:
      "Önceki bağlam sıkıştırıldı. Sohbetin tamamı görünür kalır. Sonraki model çağrılarında özet ve son mesajlar kullanılır.",
    compactSkipped: "Mevcut bağlamı henüz sıkıştırmaya gerek yok.",
    compactFailed: "Bağlam sıkıştırılamadı.",
    suggestions: [
      {
        suggestion: "Yaz",
        prompt: "[konu] hakkındaki son eğilimler üzerine bir blog yazısı yaz",
        icon: PenLineIcon,
      },
      {
        suggestion: "Araştır",
        prompt:
          "[konu] hakkında kapsamlı bir araştırma yap ve bulguları özetle.",
        icon: MicroscopeIcon,
      },
      {
        suggestion: "Topla",
        prompt: "[kaynak] üzerinden veri topla ve rapor hazırla.",
        icon: ShapesIcon,
      },
      {
        suggestion: "Öğren",
        prompt: "[konu] hakkında bilgi edin ve bir eğitim hazırla.",
        icon: GraduationCapIcon,
      },
    ],
    suggestionsCreate: [
      {
        suggestion: "Web sayfası",
        prompt: "[konu] hakkında bir web sayfası oluştur",
        icon: CompassIcon,
      },
      {
        suggestion: "Görsel",
        prompt: "[konu] hakkında bir görsel oluştur",
        icon: ImageIcon,
      },
      {
        suggestion: "Video",
        prompt: "[konu] hakkında bir video oluştur",
        icon: VideoIcon,
      },
      {
        type: "separator",
      },
      {
        suggestion: "Beceri",
        prompt:
          "Yeni bir beceriyi `skill-creator` ile adım adım oluşturacağız. Önce bu becerinin ne yapmasını istediğinizi anlatır mısınız?",
        icon: SparklesIcon,
      },
    ],
    pleaseWaitStreaming: "Lütfen mevcut yanıtın tamamlanmasını bekleyin.",
    send: "Gönder",
    runInputMode: "Çalışırken gönder",
    queueMode: "Sıraya al",
    steerMode: "Yönlendir",
    queueModeHelp: "Mevcut görev bittiğinde çalıştır",
    steerModeHelp: "İlk fırsatta mevcut görevi düzenle",
    runInputSend: "Güncelleme gönder",
    runInputTextOnly:
      "Yönlendirme için düz metin kullanın. Ek göndermek için “Sıraya al”ı seçin.",
    runInputUnsupported:
      "Referansları ve eğik çizgi komutlarını mevcut görev bittikten sonra gönderin.",
    runInputUnavailable:
      "Mesaj doğrulanmadı. Görev durumunu kontrol edip tekrar deneyin. Taslağınız korunuyor.",
    stopRun: "Mevcut görevi durdur",
    runInputQueued: "Sırada",
    runInputSteering: "Uygulanmayı bekliyor",
    runInputUnapplied: "Bu çalıştırmada uygulanmadı",
    runInputRetry: "Tekrar gönder",
    runInputCancel: "Bu mesajı kaldır",
    runInputDispatching: "Onay bekleniyor",
    runInputReplayUnavailable:
      "Bu çalıştırma sürerken değiştirildi. Yalnızca bir kısmını tekrarlamak yerine devam etmek için yeni bir mesaj gönderin.",
    stopStreamingUnavailable:
      "Rolünüz devam eden adımı durdurmaya izin vermiyor.",
    startTurnUnavailable: "Rolünüz yeni bir adım başlatmaya izin vermiyor.",
  },

  // Sidebar
  sidebar: {
    newChat: "Yeni sohbet",
    chats: "Sohbetler",
    channels: "Kanallar",
    recentChats: "Son sohbetler",
    demoChats: "Demo sohbetleri",
    agents: "Ajanlar",
    scheduledTasks: "Zamanlanmış görevler",
    agentsDisabledTooltip: "Özellik etkin değil",
  },

  // Knowledge scope for custom-agent chat
  knowledge: {
    scope: {
      title: "Bilgi kapsamı",
      description:
        "Ajanın izin verilen bilgi tabanları ve belgelerden hangilerinde arama yapabileceğini seçin.",
      buttonAll: "Bilgi · Tümü",
      buttonDisabled: "Bilgi · Kapalı",
      buttonDatasets: (datasets) => `Bilgi · ${datasets} taban`,
      buttonDatasetsAndDocuments: (datasets, documents) =>
        `Bilgi · ${datasets} taban · ${documents} dosya`,
      allDatasets: "İzin verilen tüm bilgi tabanları",
      selectedDatasets: "Seçili bilgi tabanları",
      disabled: "Kapalı",
      allDocuments: "Aranabilir tüm dosyalar",
      selectedDocuments: "Seçili dosyalar",
      searchDatasets: "Bilgi tabanlarında ara",
      searchDocuments: "Dosyalarda ara",
      selectedCount: (count) => `${count} öğe seçildi`,
      files: "Dosyalar",
      notSearchable: "Aranamaz",
      loadFailed: "Katalog yüklenemedi. Mevcut seçiminiz değişmedi.",
      selectionInvalid: "Bu seçim desteklenen boyut sınırlarını aşıyor.",
      previous: "Önceki",
      next: "Sonraki",
      agentUnavailable: "Bu ajan bilgi araçları grubuna izin vermiyor.",
      apply: "Uygula",
      historyAll: "Bilgi: izin verilen tüm tabanlar",
      historyDisabled: "Bilgi: kapalı",
      historySelected: (datasets, documents) =>
        documents > 0
          ? `Bilgi: ${datasets} taban, ${documents} dosya`
          : `Bilgi: ${datasets} taban`,
    },
  },
  coordinationTasks: {
    referenceInChat: "Ana sohbette referans ver",
    referenceWorker: (title: string) =>
      `Ana sohbette ${title} öğesine referans ver`,
    relations: "Oturum ilişkileri",
    previous: "Önceki ajanlar",
    waiting: "Girdi bekliyor",
    view: "Görüntüle",
    cancel: "Çalışanı iptal et",
    expand: "Konuşmanın tamamını aç",
    back: "Üst konuşmaya dön",
    switchWorker: "Çalışanı değiştir",
    artifacts: "Çıktılar",
    needsApproval: "Devam etmek için yukarıdaki araç onayını inceleyin.",
    authorizationRequired: "Yetki süresi doldu",
    authorizationExpired: "Bu çalışanın yetki süresi doldu.",
    renewAuthorization: "Yetkiyi yenile",
    followUp: "Bu çalışana mesaj gönder",
    replyToWorker: "Çalışanı yanıtla",
    replyPlaceholder: "Yanıtınızı yazın…",
    continueWorker: "Bu çalışanı devam ettir",
    sendingReopensWorker: "Gönderdiğinizde bu çalışan yeniden açılacak",
    textOnly:
      "Çalışanlar yalnızca metin kabul eder. Göndermek için ekleri ve referansları kaldırın.",
    loadFailed: "Çalışan yüklenemedi.",
    actionFailed: "Çalışan güncellenemedi.",
    retry: "Tekrar dene",
    status: {
      queued: "Sırada",
      running: "Çalışıyor",
      succeeded: "Tamamlandı",
      failed: "Başarısız",
      cancelling: "İptal ediliyor",
      cancelled: "İptal edildi",
    },
  },
  // Sidebar projects section
  projects: {
    title: "Projeler",
    newProject: "Yeni proje",
    namePlaceholder: "Proje adı",
    moveToProject: "Projeye taşı",
    moveToProjectHint: "Sohbeti taşımak mevcut içeriğini kaldırmaz.",
    removeFromProject: "Projeden çıkar",
    archive: "Arşivle",
    restore: "Geri yükle",
    deleteProject: "Projeyi sil",
    deleteProjectConfirm:
      "Proje silinince sohbetlerin projeyle bağlantısı kesilir. Sohbetler, geçmişleri ve dosyaları silinmez. Raftaki belgeler çöp kutusuna taşınır ve saklama süresi boyunca geri yüklenebilir.",
    archived: "Arşivlendi",
    empty: "Bu projede henüz sohbet yok.",
    newChat: "Yeni sohbet",
    create: "Oluştur",
    createFailed: "Proje oluşturulamadı",
    moveFailed: "Sohbet taşınamadı",
    archiveFailed: "Proje arşivlenemedi",
    restoreFailed: "Proje geri yüklenemedi",
    deleteFailed: "Proje silinemedi",
    switchToGrouped: "Sohbetleri projeye göre grupla",
    switchToFlat: "Sohbetleri tek listede göster",
    threads: "Sohbetler",
    threadsLoadFailed: "Proje sohbetleri yüklenemedi",
    untitled: "Başlıksız",
    settings: "Ayarlar",
    notFound: "Proje bulunamadı veya silindi.",
    projectUnavailable:
      "Sohbet projeye bağlanamadı. Mesajınız gönderilmedi. Tekrar deneyin.",
    documents: "Belgeler",
    documentsEmptyTitle: "Henüz belge yok",
    documentsEmptyHint:
      "Proje rafını oluşturmak için dosya yükleyin veya konuşma dosyalarını kaydedin.",
    instructions: "Talimatlar",
    instructionsPlaceholder:
      "Ajanın bu projede her zaman bilmesi gereken arka plan bilgileri, hedefler ve kurallar…",
    instructionsByteCount: (used, max) => `${used} / ${max} bayt`,
    instructionsTooLong: (max) =>
      `Talimatlar ${max} bayt sınırını aşıyor. Kaydetmek için kısaltın.`,
    instructionsSaved: "Kaydedildi",
    instructionsSaveFailed: "Talimatlar kaydedilemedi",
    instructionsConflict:
      "Düzenlemeye başladıktan sonra talimatlar değişti. Aşağıdaki kayıtlı sürümü inceleyin ve korumak istediğiniz değişiklikleri taslağınıza ekleyin.",
    instructionsReloadRequired:
      "Düzenlemeye başladıktan sonra talimatlar değişti. Devam etmek için kayıtlı sürümü yeniden yükleyin.",
    instructionsReload: "Kayıtlı talimatları yeniden yükle",
    instructionsEmpty: "Kayıtlı talimatlar boş.",
    instructionsReviewed: "Kayıtlı talimatları inceledim",
    documentsShelf: "Raf",
    documentsShelfHint: "Rafa eklemek için dosyaları buraya bırakın",
    uploadDocuments: "Yükle",
    uploadingDocuments: "Yükleniyor…",
    uploadDocumentFailed: "Belge yüklenemedi",
    documentFromThread: (threadName, kind) =>
      `${threadName} sohbetinden · ${kind}`,
    documentKindUpload: "yükleme",
    documentKindOutput: "çıktı",
    attachToThread: "Sohbete ekle",
    attachDialogTitle: "Sohbete ekle",
    attachDialogHint: "Belgeyi ekleyeceğiniz sohbeti seçin.",
    attachNoThreads: "Kullanılabilir sohbet yok.",
    attachFailed: "Belge eklenemedi",
    attachedToThread: (name) => `“${name}” eklendi`,
    moveDocumentToTrash: "Çöp kutusuna taşı",
    moveDocumentToTrashTitle: "Çöp kutusuna taşınsın mı?",
    moveDocumentToTrashConfirm: (name, days) =>
      `“${name}” çöp kutusuna taşınacak ve ${days} gün boyunca geri yüklenebilecek.`,
    deleteDocumentFailed: "Belge çöp kutusuna taşınamadı",
    contentMissing: "İçerik eksik",
    previewUnsupported:
      "Bu dosya türü tarayıcıda önizlenemiyor. Görüntülemek için indirin.",
    archivedDocumentsBanner:
      "Bu proje arşivlenmiş. Belgeler salt okunur. Dosya yükleyemez, projeye kaydedemez veya çöp kutusuna taşıyamazsınız.",
    conversationFiles: "Konuşma dosyaları",
    conversationFilesEmpty: "Proje sohbetlerinde henüz dosya yok.",
    threadFilesTruncated: (count) =>
      `Bu sohbetin yalnızca ilk ${count} dosyası gösteriliyor.`,
    threadFilesBrowseInThread: "Sohbetteki tüm dosyalara göz at",
    saveToProject: "Projeye kaydet",
    saveToProjectFailed: "Dosya projeye kaydedilemedi",
    savedToProject: (name) => `“${name}” rafa kaydedildi`,
    shelfNameLabel: "Raftaki ad",
    viewTrash: "Çöp kutusu",
    documentsLoadFailed: "Proje belgeleri yüklenemedi",
    threadFilesLoadFailed: "Konuşma dosyaları yüklenemedi",
    memoryTitle: "Proje belleği",
    memoryAutoExtract: "Otomatik bilgi çıkarımı",
    memoryDescription:
      "Proje konuşmalarından öğrenilen kalıcı bilgiler yalnızca bu projede kullanılır. Çıkarımı kapatmak mevcut bilgileri silmez. Artık kullanılmasını istemediğiniz bilgileri silin. Otomatik çıkarım için genel belleğin etkin olması gerekir.",
    memoryEmpty:
      "Proje belleği henüz boş. Yeni proje sohbetlerinde öğrenilen kurallar ve çıkarımlar burada görünecek.",
    memoryPromote: "Talimatlara taşı",
    memoryPromoted: "Proje talimatlarına taşındı",
    memorySaveFirst:
      "Bir bilgiyi taşımadan önce talimat değişikliklerinizi kaydedin.",
    memoryLoadFailed: "Proje belleği yüklenemedi.",
    memoryActionFailed:
      "Proje belleği güncellenemedi. Yenileyip tekrar deneyin.",
    ruleTracking: {
      track: "Kural olarak izle",
      tracked: "Bu kural izleniyor",
      history: "İzlenen kurallar",
      pending: "İncelenecek değişiklikler",
      pendingHint: "Bir değişikliği onaylayana kadar mevcut kural geçerlidir.",
      current: "Mevcut kural",
      quote: "Konuşmadan alıntı",
      effectiveDate: "Yürürlük tarihi",
      retirementDate: "Geri çekilme tarihi",
      replacement: "Yeni metin",
      replacementHint:
        "Bu kuralı değiştirmek için yukarıdaki alıntıdan en fazla 300 karakter kullanın.",
      replace: "Kuralı değiştir",
      withdraw: "Yalnızca geri çek",
      ignore: "Öneriyi yok say",
      more: "Daha fazla kural ve değişiklik yükle",
      unavailable: "Kaynak metin artık kullanılamıyor.",
      active: "Etkin",
      superseded: "Değiştirildi",
      withdrawn: "Geri çekildi",
      delete: "İzlenen kuralı sil",
      deleteLabel: (content) =>
        content
          ? `İzlenen kuralı sil: ${content}`
          : "Kaynağına erişilemeyen izlenen kuralı sil",
      deleteTitle: "İzlenen bu kural silinsin mi?",
      deleteDescription:
        "Kuralın bu sürümü proje belleğinden ve geçmişinden kaldırılır. Bu işlem geri alınamaz.",
    },
  },

  trash: {
    title: "Çöp kutusu",
    empty: "Çöp kutusu boş.",
    loadFailed: "Çöp kutusu yüklenemedi",
    retry: "Tekrar dene",
    originProject: (projectName) => `${projectName} projesinden`,
    unknownProject: "Bilinmeyen proje",
    retentionLeft: (days) =>
      days <= 0
        ? "Bir günden az kaldı"
        : days === 1
          ? "1 gün kaldı"
          : `${days} gün kaldı`,
    restore: "Geri yükle",
    restoreFailed: "Belge geri yüklenemedi",
    restoredToast: (name) => `“${name}” geri yüklendi`,
    restoreMergedToast: (name) =>
      `“${name}” raftaki mevcut içerikle eşleşti ve birleştirildi.`,
    restoreConflict:
      "Bu belgenin içeriği eksik veya hasarlı olduğundan belge çöp kutusunda kalacak.",
    restorePickProjectTitle: "Proje seçin",
    restorePickProjectHint:
      "Özgün proje silinmiş veya arşivlenmiş. Geri yüklemek için etkin bir proje seçin.",
    deletePermanently: "Kalıcı olarak sil",
    deletePermanentlyTitle: "Kalıcı olarak silinsin mi?",
    deletePermanentlyConfirm: (name) =>
      `“${name}” kalıcı olarak silinecek. Bu işlem geri alınamaz.`,
    purgeFailed: "Belge silinemedi",
    emptyTrash: "Çöp kutusunu boşalt",
    emptyTrashTitle: "Çöp kutusu boşaltılsın mı?",
    emptyTrashConfirm: (count) =>
      count === 1
        ? "1 belge kalıcı olarak silinecek. Bu işlem geri alınamaz."
        : `${count} belge kalıcı olarak silinecek. Bu işlem geri alınamaz.`,
    emptyTrashFailed: "Çöp kutusu boşaltılamadı",
  },

  backgroundTasks: {
    label: "Arka plan görevleri",
    title: "Arka plan görevleri",
    description: "Bu sohbetteki uzun süren MCP işlemleri.",
    active: "Etkin",
    recent: "Son işlemler",
    empty: "Henüz arka plan görevi yok",
    emptyHint:
      "Bu sohbette başlatılan uzun süreli MCP görevleri burada görünecek.",
    loadFailed: "Arka plan görevleri yüklenemedi",
    retry: "Tekrar dene",
    cancel: "Görevi iptal et",
    cancelling: "İptal ediliyor…",
    cancelFailed: "Görev iptal edilemedi",
    cancellationRetrying: (attempt) =>
      `İptal girişimi başarısız oldu (deneme ${attempt}). DeerFlow tekrar deneyecek.`,
    notificationRetrying: (attempt) =>
      `Sohbet bildirimi gönderilemedi (deneme ${attempt}). DeerFlow giderek artan aralıklarla tekrar deneyecek.`,
    notificationStopped:
      "Tekrarlanan veya kalıcı hatalar nedeniyle sohbet bildirimlerinin gönderimi durdu.",
    trackingDegraded:
      "Durum kontrolleri gecikiyor. DeerFlow denemeye devam ediyor.",
    viewDetails: "Ayrıntıları göster",
    hideDetails: "Ayrıntıları gizle",
    detailsFailed: "Görev ayrıntıları yüklenemedi",
    result: "Sonuç",
    resultArtifact: "Sonuç dosyası",
    inputRequired: "Girdi gerekli",
    inputUnavailable: "Bu entegrasyon yanıtınızı henüz uzak göreve iletemiyor.",
    lastPollError: "Son durum hatası",
    created: (time) => `Başlangıç: ${time}`,
    updated: (time) => `Güncelleme: ${time}`,
    status: {
      submitted: "Gönderildi",
      working: "Çalışıyor",
      inputRequired: "Girdi gerekiyor",
      completed: "Tamamlandı",
      failed: "Başarısız",
      cancelled: "İptal edildi",
    },
  },

  subagentBatches: {
    label: "Toplu işler",
    title: "Alt ajanların toplu işleri",
    description: "İlerlemesi kaydedilen toplu arka plan işleri.",
    followUpPending: "İstenen takip işlemi bu toplu işten sonra devam edecek.",
    followUpStopped: "Otomatik takip durdu.",
    workerUnavailable:
      "Toplu iş çalışanı etkin değil. Geçmiş toplu işler salt okunur modda görüntülenebilir.",
    empty: "Henüz alt ajan toplu işi yok",
    emptyHint:
      "Bu sohbette doğrudan gönderilen batch_task istekleri burada görünecek.",
    loadFailed: "Alt ajan toplu işleri yüklenemedi",
    active: "Etkin",
    recent: "Son işlemler",
    pause: "Duraklat",
    resume: "Sürdür",
    cancel: "İptal",
    retryItem: "Tekrar dene",
    exportResults: "JSONL olarak dışa aktar",
    viewResult: "Sonucu incele",
    resultTitle: "Toplu iş sonucu",
    resultDescription: "Bu öğe için kaydedilen rapor ve toplanan kanıtlar.",
    report: "Rapor",
    evidence: "Toplanan kanıtlar",
    noEvidence: "Toplanan kanıt yok",
    acceptance: "Kabul",
    noReport: "Henüz rapor kaydedilmedi.",
    loadResultFailed: "Toplu iş sonucu yüklenemedi",
    truncated: "Rapor kısaltıldı",
    omittedEvidence: (count) => `${count} kanıt kaydı atlandı`,
    pagesLabel: "Sayfalar",
    viewItems: "Öğeleri göster",
    hideItems: "Öğeleri gizle",
    itemsFailed: "Toplu iş öğeleri yüklenemedi",
    progress: (completed, total) =>
      `${total} öğeden ${completed} tanesi tamamlandı`,
    limits: (live, running) => `Canlı ${live} · çalışan ${running}`,
    status: {
      queued: "Sırada",
      running: "Çalışıyor",
      paused: "Duraklatıldı",
      completed: "Tamamlandı",
      failed: "Başarısız",
      cancelled: "İptal edildi",
    },
  },

  // Scheduled tasks
  scheduledTasks: {
    scheduleType: {
      cron: "Yinelenen",
      once: "Tek seferlik",
      interval: "Aralık",
    },
    preset: {
      label: "Yinele",
      hourly: "Saatlik",
      daily: "Günlük",
      weekly: "Haftalık",
      monthly: "Aylık",
      custom: "Özel cron",
    },
    fields: {
      minute: "Dakika",
      time: "Saat",
      weekday: "Gün",
      dayOfMonth: "Ayın günü",
      cron: "Cron ifadesi",
      cronPlaceholder: "0 9 * * *",
      runAt: "Çalıştırma zamanı",
      invalidRunAt:
        "Seçilen saat diliminde bu yerel saat mevcut değil. Başka bir saat seçin.",
      timezone: "Saat dilimi",
      intervalAmount: "Her",
      intervalUnit: "Aralık birimi",
      intervalUnitSeconds: "saniye",
      intervalUnitMinutes: "dakika",
      intervalUnitHours: "saat",
      intervalMinHint: "En az {n} saniye.",
    },
    weekdays: {
      mon: "Pzt",
      tue: "Sal",
      wed: "Çar",
      thu: "Per",
      fri: "Cum",
      sat: "Cmt",
      sun: "Paz",
    },
    preview: "Önizleme",
    cronHelp: "crontab.guru sitesini aç",
    create: {
      agent: "Ajan",
      leadAgent: "Varsayılan ajan",
    },
    search: {
      clear: "Aramayı temizle",
      noResults: "Arama ve filtrelerinizle eşleşen görev yok.",
    },
    page: {
      description:
        "DeerFlow’un sizin için belirli zamanlarda çalıştırdığı görevler. Herhangi bir sohbette de görev isteyebilirsiniz.",
      descriptionNoChat:
        "DeerFlow’un sizin için belirli zamanlarda çalıştırdığı görevler.",
      newTask: "Yeni görev",
      tabs: {
        all: "Tümü",
        active: "Etkin",
        paused: "Duraklatıldı",
        finished: "Bitti",
      },
      tabsLabel: "Duruma göre filtrele",
      search: "Görev ara",
      emptyTitle: "Henüz zamanlanmış görev yok",
      emptyBody:
        "Herhangi bir sohbette örneğin “Hafta içi her gün saat 09.00’da GitHub bildirimlerimi özetle” yazın veya buradan görev oluşturun.",
      emptyBodyNoChat:
        "Bir görev oluşturun, DeerFlow belirlediğiniz zamanda çalıştırsın.",
      threadFilter: "Bu sohbetin görevleri gösteriliyor",
      showAll: "Tümünü göster",
      schedulerOffTitle: "Bu sunucuda otomatik çalıştırma kapalı",
      schedulerOffBody:
        "Yönetici zamanlayıcıyı açana kadar görevler planlanan zamanda çalışmaz. Görevleri ve geçmişlerini görüntüleyebilir, istediğiniz görevi şimdi bir kez çalıştırabilirsiniz.",
      createBlocked: "Otomatik çalıştırma kapalıyken yeni görev oluşturulamaz.",
      unavailableTitle: "Bu sunucuda zamanlanmış görevler kullanılamıyor",
      unavailableBody: "Yöneticinizden etkinleştirmesini isteyin.",
      selectHint: "Ayrıntılarını görmek için bir görev seçin.",
      tabCount: "{tab}, {count}",
      loading: "Görevler yükleniyor…",
      taskNotInChat: "Bu görev bu sohbete ait değil.",
    },
    time: {
      today: "Bugün {time}",
      tomorrow: "Yarın {time}",
      yesterday: "Dün {time}",
      yourTime: "Yerel saatinizle {time}",
    },
    timeInline: {
      today: "bugün {time}",
      tomorrow: "yarın {time}",
      yesterday: "dün {time}",
      yourTime: "Yerel saatinizle {time}",
    },
    list: {
      next: "Sonraki: {time}",
      pausedByAgentOn: "Ajan duraklattı · {time}",
      autoPausedLine: "Duraklatıldı: art arda 3 kez hedefe ulaşılamadı",
      finishedLimit: "Bitti · {max} çalıştırma hakkının tamamı kullanıldı",
      finishedEnd: "Bitti · bitiş zamanı geçti",
      runningNow: "Şu anda çalışıyor",
    },
    detail: {
      agent: "Ajan",
      runsCount: "{count} çalıştırma",
      runsCountOne: "{count} çalıştırma",
      noRuns: "Henüz çalıştırılmadı",
      loadFailed: "Zamanlanmış görevler yüklenemedi",
      runs: "Çalıştırmalar",
      stopsWhen: "Durma koşulu",
      does: "Yapılacak iş",
      goal: "Her çalıştırmanın hedefi",
      notes: "Sohbet notları",
      history: "Geçmiş",
      next: "Sonraki: {time}",
      firstRun: "İlk çalıştırma: {time}",
      notWhilePaused: "Duraklatıldığı sürece çalışmaz",
      ifResumed: "Sürdürülürse sonraki çalıştırma: {time}",
      noMoreRuns: "Bitti · tekrar çalışmayacak",
      showAll: "Tümünü göster",
      showLess: "Daha az göster",
      createdInChat: "Sohbette oluşturuldu",
      openChat: "Sohbeti aç",
      contextFresh: "Her çalıştırmada yeni sohbet başlar",
      contextReuse: "Mevcut bir sohbette çalışır",
      copyTaskId: "Görev kimliğini kopyala",
      copied: "Kopyalandı",
      moreActions: "Diğer işlemler",
      agentLine: "Ajan: {name}",
    },
    stop: {
      pausesItself: "{condition} koşulunda kendiliğinden duraklar",
      reached: "Ulaşıldı: {time}",
      noRule: "Siz duraklatana kadar çalışır",
      afterRuns: "{max} otomatik çalıştırmadan sonra",
      atTime: "Saat {time}",
      capRuns: "Güvenlik sınırı: {max} çalıştırma",
      capRunsUsed: "Güvenlik sınırı: {used}/{max} çalıştırma kullanıldı",
      capEnd: "Güvenlik sınırı: bitiş {time}",
      capBoth:
        "Güvenlik sınırı: {max} çalıştırma veya {time}, hangisi önce gelirse",
      trialsDontCount: "Deneme çalıştırmaları sayılmaz.",
      autoPauseRule: "Art arda 3 çalıştırmada hedefe ulaşılmazsa duraklar",
      goalTooltip:
        "DeerFlow her çalıştırmadan sonra sonucu bu hedefe göre kontrol eder. Hedefe ulaşılmadıysa ajan aynı çalıştırmada devam eder. Hedefe ulaşmak zamanlamayı sona erdirmez.",
    },
    notice: {
      pausedByAgentTitle: "Ajan duraklattı",
      pausedByAgentBody:
        "Ajan, {time} tarihli çalıştırmada durma koşulunuzun sağlandığını belirleyip görevi duraklattı. Yalnızca devam etmesini istiyorsanız sürdürün.",
      seeThatRun: "Bu çalıştırmayı göster",
      autoPausedTitle: "Duraklatıldı: art arda 3 kez hedefe ulaşılamadı",
      autoPausedBody:
        "Son neden: {reason}. Sürdürürseniz sayaç korunur ve bir kez daha hedefe ulaşılamazsa görev yine duraklar. Hedefi veya talimatları düzenlerseniz sayaç sıfırlanır.",
      editGoal: "Hedefi düzenle",
      openLatestRun: "Son çalıştırmayı aç",
      resumeAnyway: "Yine de sürdür",
      limitTitle: "Bitti: {max} çalıştırma hakkının tamamı kullanıldı",
      limitBodyRuns:
        "Devam etmek için çalıştırma sınırını artırın veya kaldırın, ardından görevi sürdürün.",
      limitBodyEnd:
        "Devam etmek için bitiş zamanını ileri alın veya kaldırın, ardından görevi sürdürün.",
      endTitle: "Bitti: bitiş zamanı ({time}) geçti",
      extendLimit: "Sınırı artır",
      onceFinished: "Bitti: bu tek seferlik görev çalıştırıldı.",
      onceFailed:
        "Bu tek seferlik görev tamamlanmadı. Tekrar çalıştırmak için zamanı düzenleyin.",
    },
    renew: {
      title: "Güvenlik sınırını artır",
      bodyRuns:
        "Otomatik çalıştırmaların {used}/{max} kadarı kullanıldı. Sürdürmek için sınırı artırın veya kaldırın.",
      bodyEnd:
        "Bitiş zamanı ({time}) geçti. Sürdürmek için daha ileri bir zaman seçin.",
      removeCap: "Bu sınırı kaldır",
      removeCapBlocked:
        "Sohbette oluşturulan ve saatte birden sık çalışan görevler için güvenlik sınırı gerekir.",
      submit: "Sürdür",
    },
    notificationGroup: {
      savedUnavailable:
        "Bu görev için bir grup kayıtlı ancak sunucuda grup bildirimleri kullanılamıyor.",
      clearSaved: "Grup bildirimini kaldır",
      bind: "Feishu grubu bağla",
      bindWecom: "WeCom grubu bağla",
      bindQq: "QQ grubu bağla",
      name: "Grup adı",
      nameHint:
        "Bildirim hedefi seçerken tanıyabilmeniz için gruba ad verin. Adını değiştirmek için grubu yeniden bağlayın.",
      refresh: "Grup listesini yenile",
      bindInstructions:
        "Botu gruba ekleyin, ardından grupta botu etiketleyip bu komutu gönderin. Bağladıktan sonra grup listesini yenileyin.",
      generating: "Bağlama kodu oluşturuluyor…",
      bindFailed: "Bağlama kodu oluşturulamadı. Tekrar deneyin.",
      command: "Grup bağlama komutu",
      expiresAt: "Geçerlilik sonu: {time}.",
      copy: "Komutu kopyala",
      copied: "Kopyalandı",
      copyFailed: "Kopyalanamadı. Yukarıdaki komutu seçip kopyalayın.",
      newCode: "Yeni kod oluştur",
      close: "Bağlama talimatlarını kapat",
      label: "Bir gruba da bildir (isteğe bağlı)",
      detailLabel: "Ek grup",
      none: "Ek grup yok",
      personalHint:
        "Kişisel bildirimleriniz değişmez. Seçilen grup da görev güncellemelerini alır.",
      emptyHint: "Aşağıdan bir grup bağlayıp listeyi yenileyin.",
      loading: "Gruplar yükleniyor…",
      unavailable: "Seçili grup kullanılamıyor",
      unavailableHint:
        "Seçili grup artık kullanılamıyor. Grubu koruyabilir, kaldırabilir veya başka bir grup seçebilirsiniz.",
      unnamed: "Grup adı alınamadı",
      unnamedHint: "Grubu seçmeden önce tanınabilir bir adla yeniden bağlayın.",
      loadFailed:
        "Gruplar yüklenemedi. Seçiminiz korundu. Diğer değişiklikleri kaydedebilir veya seçimi kaldırabilirsiniz.",
    },
    form: {
      createTitle: "Yeni zamanlanmış görev",
      editTitle: "Görevi düzenle",
      title: "Başlık",
      instructions: "Talimatlar",
      instructionsHint: "Her çalıştırmada yapılacak iş.",
      stopCondition: "Durma koşulu (isteğe bağlı)",
      stopConditionHint:
        "Her çalıştırmada bu koşul kontrol edilir ve sağlandığında görev duraklar. Örneğin “kontrol listesindeki tüm öğeler işaretlendi”.",
      goal: "Her çalıştırmanın hedefi (isteğe bağlı)",
      goalHint:
        "Tek bir çalıştırmada ulaşılması gereken sonuç. Her çalıştırmadan sonra kontrol edilir.",
      goalNeedsFresh:
        "Hedef belirlemek için her çalıştırmada yeni bir sohbet başlatılmalıdır.",
      maxRuns: "Güvenlik sınırı: çalıştırma sayısı",
      maxRunsHint:
        "Görev boyunca otomatik çalıştırma sayısı. Denemeler hariç şu ana kadar {used} kez çalıştırıldı.",
      endAt: "Güvenlik sınırı: son bitiş zamanı",
      invalidEndAt:
        "Seçilen saat diliminde bu bitiş zamanı mevcut değil. Başka bir zaman seçin.",
      labelWithZone: "{label} ({tz})",
      contextLabel: "Çalıştırma yeri",
      clear: "Temizle",
      frequentNeedsCap:
        "Sohbette oluşturulan ve saatte birden sık çalışan görevler için güvenlik sınırı gerekir.",
      schedule: "Çalıştırmalar",
      agent: "Ajan",
      advanced: "Gelişmiş",
      contextFresh: "Her çalıştırma için yeni sohbet başlat",
      contextReuse: "Mevcut bir sohbette çalıştır",
      chatId: "Sohbet kimliği",
      reuseNoticeTitle: "Bu sohbetin geçmişini kullanır",
      reuseNoticeDescription:
        "Planlanan zamanda sohbet meşgulse çalıştırma sıraya alınır ve sohbet boşaldığında başlar. Bekleme süresi belirlenen sınırı aşarsa çalıştırma başarısız olur.",
      create: "Oluştur",
      save: "Değişiklikleri kaydet",
      required: "Başlığı, talimatları ve zamanlamayı doldurun.",
      endAtPassed: "Önceki bitiş zamanı geçti. Yeni bir zaman belirleyin.",
      copySuffix: "(kopya)",
    },
    actions: {
      edit: "Düzenle",
      pause: "Duraklat",
      resume: "Sürdür",
      runNow: "Şimdi bir kez çalıştır",
      duplicate: "Çoğalt",
      delete: "Sil",
      openTask: "Görevi aç",
      openChat: "Sohbeti aç",
      busyRunning: "Şu anda çalışıyor. Bittiğinde tekrar deneyin",
      busyQueued:
        "Bir çalıştırma başlamayı bekliyor. İptal etmek için duraklatın",
      busyQueuedPaused:
        "Bir çalıştırma başlamayı bekliyor. Bittiğinde tekrar deneyin",
      alreadyQueued: "Zaten başlamayı bekleyen bir çalıştırma var",
      deleteTitle: "“{title}” silinsin mi?",
      deleteBody:
        "Önceki çalıştırmaların sohbetleri listenizde kalır. Bu işlem geri alınamaz.",
    },
    feedback: {
      created: "Görev oluşturuldu",
      saved: "Değişiklikler kaydedildi",
      paused: "Duraklatıldı",
      resumed: "Sürdürülüyor · sonraki çalıştırma {time}",
      resumedNoTime: "Sürdürülüyor",
      deleted: "Görev silindi",
      trialStarted: "Deneme çalıştırması başladı",
      trialQueued: "Deneme sıraya alındı. Yer açılınca başlayacak",
      alreadyQueued:
        "Zaten başlamayı bekleyen bir çalıştırma olduğundan yeni deneme eklenmedi",
    },
    errors: {
      create: "Zamanlanmış görev oluşturulamadı",
      update: "Zamanlanmış görev güncellenemedi",
      pause: "Zamanlanmış görev duraklatılamadı",
      resume: "Zamanlanmış görev sürdürülemedi",
      trigger: "Deneme çalıştırması başlatılamadı",
      delete: "Zamanlanmış görev silinemedi",
      withReason: "{action}: {reason}",
    },
    status: {
      enabled: "Etkin",
      paused: "Duraklatıldı",
      running: "Şu anda çalışıyor",
      completed: "Bitti",
      failed: "Başarısız",
      cancelled: "İptal edildi",
      pausedByAgent: "Ajan duraklattı",
      autoPaused: "Otomatik duraklatıldı",
      deleted: "Silindi",
    },
    history: {
      navigation: "Çalıştırma geçmişi sayfaları",
      newer: "Daha yeni çalıştırmalar",
      older: "Daha eski çalıştırmalar",
      latest: "Son çalıştırmalar",
      page: "Sayfa {page}",
      paused:
        "Eski sayfalarda otomatik yenileme duraklatılır. Güncel veriler için son çalıştırmalara dönün.",
      loading: "Çalıştırmalar yükleniyor…",
      loadFailed: "Çalıştırma geçmişi yüklenemedi.",
      retry: "Tekrar dene",
      runNumber: "Çalıştırma {n}",
      tokens: "{count} token",
      continuations: "Hedefe ulaşmak için {n} kez daha devam etti",
      details: "Ayrıntılar",
      listLabel: "Bu görevin çalıştırmaları",
      waitingForSlot: "Yer açılması bekleniyor",
    },
    runTrigger: {
      scheduled: "Zamanlanmış çalıştırma",
      manual: "Deneme çalıştırması",
    },
    runStatus: {
      queued: "Sırada",
      launching: "Başlatılıyor",
      running: "Çalışıyor",
      success: "Tamamlandı",
      unmet: "Hedefe ulaşılamadı",
      failed: "Başarısız",
      skipped: "Atlandı",
      interrupted: "Kesintiye uğradı",
    },
    goal: {
      met: "Hedefe ulaşıldı",
      stopRequested: "Bu çalıştırma görevi duraklattı",
      assumptionBadge: "Varsayım yapıldı",
      assumptionTooltip:
        "Ajan, talimatlarınızda belirtilmeyen bir ayrıntıyı tamamladı ve bunu yanıtında belirtti. Kontrol etmek için çalıştırmayı açın.",
      unchecked: "Hedef kontrol edilemedi",
      reasons: {
        missingEvidence: "Hedef kontrolü: kanıt eksik",
        needsUserInput: "Girdiniz gerekiyor",
        externalWait: "Hedef kontrolü: dışarıdan bir işlem bekleniyor",
        runFailed: "Hedef kontrolü: iş tamamlanmadı",
        goalNotMetYet: "Hedef kontrolü: henüz ulaşılmadı",
        maxContinuations: "Devam sınırına ulaşıldı",
        noProgress: "Adımlar arasında ilerleme yok",
        tokenCapped: "Token bütçesi doldu",
        loopCapped: "Tekrarlanan araç çağrıları güvenlik sınırına ulaştı",
        recursionCapped: "Çalıştırma adım sınırına ulaştı",
        evaluatorFailed:
          "Hedef kontrol edilemedi. Çalıştırmada sorun olmayabilir",
        noDurableEndOfTurn: "Hedef kontrol edilemedi: son yanıt kaydedilmedi",
        threadChanged:
          "Hedef kontrol edilemedi: kontrol sırasında sohbet değişti",
        noVerdict: "Hedefle ilgili karar yok",
      },
    },
    runErrors: {
      restarted:
        "Kesintiye uğradı: çalıştırma sırasında DeerFlow yeniden başlatıldı",
      leaseLost: "Kesintiye uğradı: çalıştıran sunucu yanıt vermeyi durdurdu",
      queueTimeout: "Atlandı: yer açılması için çok uzun süre beklendi",
      pausedWhileQueued: "Görev duraklatıldığı için iptal edildi",
      deletedWhileQueued: "Görev silindiği için iptal edildi",
      endReached: "Atlandı: güvenlik sınırına ulaşıldı",
      interrupted: "Tamamlanmadan durduruldu",
      launchFailed: "Çalıştırma başlatılamadı",
      failed:
        "Çalıştırma sırasında hata oluştu. Nerede durduğunu görmek için sohbeti açın.",
    },
    apiErrors: {
      generic: "Bir sorun oluştu.",
      invalidRequest: "Bazı alanlar geçersiz.",
      invalidSchedule: "Zamanlama geçersiz.",
      invalidScheduleType: "Bu zamanlama türü desteklenmiyor.",
      invalidTimezone: "Bilinmeyen saat dilimi.",
      intervalTooShort: "En az {min_seconds} saniyelik bir aralık seçin.",
      intervalTooLong: "En fazla 30 günlük bir aralık seçin.",
      onceInPast: "Gelecekte bir zaman seçin.",
      onceTooSoon:
        "Şu andan en az {min_seconds} saniye sonrası için bir zaman seçin.",
      onceTimePassed:
        "Bu tek seferlik görevin zamanı geçti. Sürdürmek için zamanı düzenleyin.",
      invalidContextMode: "Bu sohbet seçeneği desteklenmiyor.",
      reuseThreadRequiresThread: "Görevin çalışacağı sohbeti seçin.",
      threadNotFound: "Sohbet bulunamadı.",
      invalidAssistant: "Ajan adı geçersiz.",
      unknownAssistant: "Ajan bulunamadı.",
      invalidGoal: "Hedef boş veya {max_chars} karakterden uzun.",
      goalRequiresFreshThread:
        "Hedef belirlemek için her çalıştırmada yeni bir sohbet başlatılmalıdır.",
      invalidStopCondition:
        "Durma koşulu en fazla {max_chars} karakter olabilir.",
      invalidNotificationGroup:
        "Bu Feishu grubu artık kullanılamıyor. Başka bir grup seçin veya ek bildirimi kaldırın.",
      invalidMaxRuns: "Çalıştırma sınırı en az 1 olan bir tam sayı olmalıdır.",
      endAtInPast: "Gelecekte bir bitiş zamanı seçin.",
      endAtBeforeFirstRun:
        "Bitiş zamanı en az bir çalıştırmaya izin vermelidir.",
      frequentRequiresLimit:
        "Saatte birden sık çalışan görevler için çalıştırma sayısı veya bitiş zamanı sınırı gerekir.",
      maxRunsNotAboveUsed:
        "Çalıştırma sınırı kullanılan sayıdan ({used}) büyük olmalıdır.",
      limitsExhaustedRuns:
        "{max_runs} otomatik çalıştırma hakkının tamamı kullanıldı. Sürdürmek için sınırı artırın.",
      limitsExhaustedEnd:
        "Bitiş zamanı ({end_at}) geçti. Sürdürmek için daha ileri bir bitiş zamanı belirleyin.",
      taskNotFound: "Bu görev artık mevcut değil.",
      taskRunning: "Bu görev şu anda çalışıyor. Bittiğinde tekrar deneyin.",
      runQueued:
        "Bir çalıştırma başlamayı bekliyor. İptal etmek için görevi duraklatıp tekrar deneyin.",
      taskChanged: "Bu görev az önce değişti. Yenileyip tekrar deneyin.",
      taskFinished: "Bu görev bittiği için duraklatılamaz.",
      taskQuotaExceeded:
        "Duraklatılanlar dahil sohbetlerde oluşturulmuş {limit} etkin göreviniz var. Yeni görev oluşturmak için bazılarını silin.",
      schedulerNotRunning:
        "Bu sunucuda otomatik çalıştırma kapalı olduğundan yeni görev oluşturulamaz.",
      schedulerUnavailable:
        "Bu sunucuda şu anda zamanlanmış görevler kullanılamıyor.",
      triggerFailed: "Çalıştırma başlatılamadı.",
      permissionDenied: "Bu işlem için yetkiniz yok.",
    },
    events: {
      stoppedWithCondition:
        "Ajan “{title}” görevini duraklattı. Durma koşulu sağlandı: {condition}",
      stopped:
        "Durma koşulu sağlandığı için ajan “{title}” görevini duraklattı.",
      autoPaused:
        "“{title}” otomatik duraklatıldı: art arda 3 kez hedefe ulaşılamadı.",
      finishedRuns: "“{title}” bitti: {max} çalıştırmanın tamamı yapıldı.",
      finishedOneRun: "“{title}” bitti: tek seferlik çalıştırma tamamlandı.",
      finishedEnd: "“{title}” bitti: bitiş zamanı geçti.",
      finished: "“{title}” bitti.",
      onceDone: "“{title}” çalıştırıldı.",
      onceFailed: "“{title}” tamamlanmadı.",
      label: "Zamanlanmış görev güncellemesi",
      suffixLastFailed: "Son çalıştırma başarısız oldu.",
      suffixLastUnmet: "Son çalıştırmada hedefe ulaşılamadı.",
      suffixLastInterrupted: "Son çalıştırma kesintiye uğradı.",
      untitledTask: "Başlıksız görev",
    },
    card: {
      runs: "Çalıştırmalar",
      stopsWhen: "Durma koşulu",
      results: "Sonuçlar",
      resultsFresh: "Her çalıştırmada yeni sohbet açılır",
      resultsReuse: "Bu sohbete gönderildi",
      footer:
        "Denemeler sınıra dahil değildir. Zamanı veya durma koşulunu değiştirmek için buraya yazmanız yeterli.",
      deleted: "Bu görev silindi.",
      trialStarted: "Deneme çalıştırması başladı",
      schedulerOff:
        "Bu sunucuda otomatik çalıştırma kapalı olduğundan görev planlanan zamanda çalışmayacak.",
      refreshFailed: "Görev yenilenemedi.",
      label: "Zamanlanmış görev: {title}",
    },
    runThread: {
      scheduledRun: "Zamanlanmış çalıştırma",
      trialRun: "Deneme çalıştırması",
      runNumber: "çalıştırma {n}",
      instructions: "Görev talimatları (otomatik gönderildi)",
      stopsWhen: "Durma koşulu: {condition}",
      notes: "Sohbet notları",
      openTask: "Görevi aç",
    },
    header: {
      countLabel: "Bu sohbette {count} zamanlanmış görev var",
      countLabelOne: "Bu sohbette 1 zamanlanmış görev var",
      runTask: "Zamanlanmış görev",
    },
    recipes: {
      label: "Hızlı oluştur",
      trending: {
        title: "Günlük GitHub Trending özeti",
        desc: "Bugünün en popüler 10 deposunu özetle",
        prompt:
          "web_search ile bugünün GitHub Trending sayfasını aç ve ilk 10 depoyu özetle. Her deponun adını, ana programlama dilini ve bugünkü yıldız sayısı değişimini yaz. Ne işe yaradığını ve neden popüler olduğunu tek satırda açıkla. Markdown listesi olarak sun.",
      },
      news: {
        title: "Günlük teknoloji haberleri",
        desc: "Günün önemli teknoloji haberlerini topla ve özetle",
        prompt:
          "web_search ile yapay zekâ, geliştirici araçları, altyapı ve güvenlik alanlarında günün öne çıkan haberlerini topla. En önemli 5 haberi başlık, kaynak ve tek satırlık bir çıkarımla özetle. Markdown listesi olarak sun.",
      },
      issues: {
        title: "GitHub kayıtlarını sınıflandır",
        desc: "Bir deponun açık kayıtlarını sınıflandır ({{repo}} alanını doldurun)",
        prompt:
          "{{repo}} deposundaki açık kayıtları sınıflandır. En yeni 10 kaydı listele, her birini hata, özellik veya soru olarak etiketle. Uzun süredir güncellenmeyenleri ve yüksek önceliklileri işaretle. İlk katkı için uygun 2 kayıt öner. {{repo}} yerine hedef depoyu yaz (sahip/ad). Markdown tablosu olarak sun.",
      },
      weekly: {
        title: "Haftalık rapor",
        desc: "Her pazartesi haftalık özet hazırla",
        prompt:
          "Bu hafta tamamlanan işleri, ilerlemeyi engelleyen konuları ve gelecek haftanın en önemli 3 önceliğini içeren kısa, kolay okunur bir rapor hazırla.",
      },
    },
  },

  // Agents
  agents: {
    title: "Ajanlar",
    description:
      "Özel istemler ve yeteneklerle donatılmış ajanlar oluşturun ve yönetin.",
    newAgent: "Yeni ajan",
    importAgent: "Ajanı içe aktar",
    importTitle: "Özel ajanı içe aktar",
    importDescription:
      "Ajanın yerel adını seçin. Mevcut ajanların üzerine yazılmaz.",
    importName: "Ajan adı",
    importInvalidFile: "Dosya geçerli JSON içermiyor",
    importSuccess: "Ajan içe aktarıldı",
    exportAgent: "Ajanı dışa aktar",
    exportSuccess: "Ajan paketi indirildi",
    emptyTitle: "Henüz özel ajan yok",
    emptyDescription: "Özel bir sistem istemiyle ilk ajanınızı oluşturun.",
    featureDisabledTitle: "Ajan özelliği etkin değil",
    featureDisabledDescription:
      "Bu özellik sunucuda etkin değil. Yöneticinize başvurun.",
    chat: "Sohbet",
    delete: "Sil",
    deleteConfirm:
      "Bu ajanı silmek istediğinizden emin misiniz? Bu işlem geri alınamaz.",
    deleteSuccess: "Ajan silindi",
    newChat: "Yeni sohbet",
    createPageTitle: "Ajanınızı tasarlayın",
    createPageSubtitle:
      "İstediğiniz ajanı anlatın, sohbet ederek oluşturmanıza yardımcı olayım.",
    nameStepTitle: "Yeni ajanınıza ad verin",
    nameStepHint:
      "Yalnızca harf, rakam ve kısa çizgi kullanın. Ad küçük harfle saklanır (ör. kod-inceleyici)",
    nameStepPlaceholder: "Ör. kod-inceleyici",
    nameStepContinue: "Devam et",
    nameStepInvalidError:
      "Geçersiz ad. Yalnızca harf, rakam ve kısa çizgi kullanın",
    nameStepAlreadyExistsError: "Bu adda bir ajan zaten var",
    nameStepNetworkError:
      "Ağ isteği başarısız oldu. Ağınızı veya sunucu bağlantınızı kontrol edin",
    nameStepCheckError: "Adın kullanılabilirliği doğrulanamadı. Tekrar deneyin",
    nameStepCheckErrorWithDetail: "Ad kontrolü başarısız: {detail}",
    nameStepApiDisabledError:
      "Özel ajan yönetimi bu sunucuda etkin değil. Yöneticinize başvurun.",
    nameStepBootstrapMessage:
      "Yeni özel ajanın adı {name}. Kaydetmeden önce amacını, davranışını ve SOUL.md dosyasını tasarlamama yardım et.",
    save: "Ajanı kaydet",
    saving: "Ajan kaydediliyor…",
    saveRequested:
      "Kaydetme isteği alındı. DeerFlow ilk sürümü oluşturup kaydediyor.",
    saveHint:
      "Henüz ilk taslak olsa bile ajanı sağ üstteki menüden istediğiniz zaman kaydedebilirsiniz.",
    saveCommandMessage:
      "Şimdiye kadar konuştuklarımıza dayanarak bu özel ajanı şimdi kaydet. Bu mesajı kaydetme işlemine açık onayım olarak kabul et. Eksik ayrıntılar varsa makul varsayımlarda bulun, İngilizce kısa bir ilk SOUL.md dosyası oluştur ve benden tekrar onay istemeden hemen setup_agent çağrısı yap.",
    agentSaveFailed:
      "DeerFlow bu ajanı kaydedemedi. Araç hatasını inceleyip tekrar deneyin.",
    agentCreatedPendingRefresh:
      "DeerFlow kayıtlı ajanı doğrulayamadı. Tekrar kaydetmeyi deneyin.",
    more: "Diğer işlemler",
    agentCreated: "Ajan oluşturuldu!",
    startChatting: "Sohbete başla",
    backToGallery: "Galeriye dön",
    settings: "Ajan ayarları",
    settingsTitle: "Ajan ayarları",
    settingsDisplayName: "Görünen ad",
    settingsDisplayNameTooLong:
      "Görünen ad en fazla 100 Unicode kod noktası içerebilir.",
    settingsDisplayNameHint:
      "Unicode desteklenir. Ajan kimliğini kullanmak için boş bırakın",
    settingsToolGroups: "Araç erişimi",
    settingsToolGroupsHint:
      "Bu ajanın ve devrettiği görevlerin kullanabileceği araç gruplarını sınırlayın.",
    settingsToolGroupsAll: "Yapılandırılmış tüm araç gruplarını kullan",
    settingsToolGroupsLoadFailed: "Araç grupları yüklenemedi.",
    settingsToolGroupUnavailable: "kullanılamıyor",
    settingsDescription:
      "Ajanın görünen adını ve varsayılan model ayarlarını seçin. Model değişiklikleri sonraki mesajda uygulanır.",
    settingsKnowledge: "Varsayılan bilgi kapsamı",
    settingsKnowledgeHint:
      "Yeni konuşmalarda bu bilgi kapsamı kullanılır. Her mesaj için ayrı seçim yapabilirsiniz. Tüm bilgi tabanlarını seçmek bağlantıyı kaldırır.",
    settingsKnowledgeReset: "Tüm bilgi tabanlarını kullan",
    settingsKnowledgeSaveToolAccess:
      "Varsayılan bilgi tabanlarını seçmeden önce araç erişimini kaydedin.",
    settingsModel: "Varsayılan model",
    settingsModelDefault: "Genel varsayılanı kullan",
    settingsModelSwitchNeedsCatalog:
      "Bu değişikliği kaydetmeden önce seçilen modeli yükleyin. Yüklemeyi tekrar deneyin veya diğer değişiklikleri kaydetmek için özgün modele dönün.",
    settingsReasoningUnsupported: "desteklenmiyor",
    settingsThinkingRequiredHint:
      "Bu model düşünme modu gerektiriyor. Kayıtlı “Kapalı” ayarı çalıştırmayı engelleyebilir. “Devral” veya “Açık” seçeneğini seçin.",
    settingsReasoningUnsupportedHint:
      "Seçilen model kayıtlı değeri desteklemiyor. “Devral” seçeneğini veya desteklenen bir değeri seçin.",
    settingsTemperature: "Sıcaklık",
    settingsTemperatureHint:
      "0 = belirlenimci, yüksek değerler = daha yaratıcı (0–2).",
    settingsMaxTokens: "En fazla çıktı tokenı",
    settingsMaxTokensPlaceholder: "Modelden devral",
    settingsThinking: "Düşünme modu",
    settingsThinkingOn: "Açık",
    settingsThinkingOff: "Kapalı",
    settingsReasoningEffort: "Akıl yürütme düzeyi",
    settingsInherit: "Devral",
    settingsSaved: "Ajan ayarları kaydedildi",
    settingsInvalidTemperature: "Sıcaklık 0 ile 2 arasında olmalıdır",
    settingsInvalidMaxTokens:
      "Çıktı tokenı üst sınırı 200.000’i aşmayan pozitif bir tam sayı olmalıdır",
  },

  // Breadcrumb
  breadcrumb: {
    workspace: "Çalışma alanı",
    chats: "Sohbetler",
  },

  // Workspace
  workspace: {
    officialWebsite: "DeerFlow’un resmî web sitesi",
    githubTooltip: "GitHub’da DeerFlow",
    settingsAndMore: "Ayarlar ve diğer seçenekler",
    visitGithub: "GitHub’da DeerFlow",
    reportIssue: "Sorun bildir",
    contactUs: "Bize ulaşın",
    about: "DeerFlow hakkında",
    logout: "Oturumu kapat",
    gatewayUnavailable: "Ağ geçidi geçici olarak kullanılamıyor.",
    gatewayUnavailableRetrying: "Arka planda tekrar deneniyor…",
    modelLoadFailed:
      "Modeller yüklenemedi. Model seçimi ve token kullanımı görüntülenemeyebilir.",
    modelLoadRetry: "Tekrar dene",
    modelLoadRetrying: "Tekrar deneniyor…",
  },

  // Conversation
  conversation: {
    noMessages: "Henüz mesaj yok",
    startConversation: "Mesajları burada görmek için bir konuşma başlatın",
    branchCreated: "Konuşma dalı oluşturuldu",
    branchFailed: "Konuşma dallandırılamadı.",
    streamReplayGap:
      "Bazı canlı güncellemelerin süresi doldu. Konuşma kayıtlı durumdan geri yüklendi.",
    sandboxBusy:
      "Yalıtılmış ortamlar geçici olarak kullanılamıyor. Kısa süre sonra tekrar deneyin.",
    streamServerError: (status) =>
      `Hizmet geçici olarak kullanılamıyor (HTTP ${status}). Tekrar deneyin.`,
    outlineLabel: "Konuşma ana hatları",
    outlineAttachmentFallback: "Görsel veya dosya mesajı",
  },

  // Chats
  chats: {
    runStatus: {
      scheduled: "Zamanlandı",
      queued: "Sırada",
      running: "Çalışıyor",
      waiting: "Yanıtınızı bekliyor",
      completed: "Tamamlandı",
      failed: "Çalıştırma başarısız oldu",
    },
    deleteChat: "Sohbeti sil",
    deleteConfirm: (title) =>
      `“${title}” silinsin mi? Konuşma ve dosyaları silinecek. Bu işlem geri alınamaz.`,
    deleteFailed: "Sohbet silinemedi. Tekrar deneyin.",
    noActiveChats: "Yakın zamanda sohbet yok",
    activeChats: "Son sohbetler",
    archivedChats: "Arşivlendi",
    archiveChat: "Sohbeti arşivle",
    restoreChat: "Sohbeti geri yükle",
    archiveSuccess: "Sohbet arşivlendi",
    restoreSuccess: "Sohbet geri yüklendi",
    archiveFailed: "Arşivlenmiş sohbet güncellenemedi",
    archiveDescription:
      "Arşivleme mesajları ve dosyaları korur. Çalışan ve zamanlanmış görevler devam eder.",
    undoArchive: "Geri al",
    noArchivedChats: "Arşivlenmiş sohbet yok",
    noMatchingChats: "Yüklenen konuşmalarda eşleşen sohbet yok",
    loadChatsFailed: "Konuşmalar yüklenemedi",
    retryLoadChats: "Tekrar dene",
    searchChats: "Sohbetlerde ara",
    branchLabel: (title, parentTitle) =>
      `${title}, ${parentTitle} konuşmasının dalı`,
    loadMoreToSearch: "Daha eski konuşmalarda aramak için daha fazla yükleyin",
    loadingMore: "Daha fazla yükleniyor…",
    loadOlderChats: "Eski sohbetleri yükle",
    pinChat: "Sohbeti sabitle",
    unpinChat: "Sabitlemeyi kaldır",
    pinChatFailed: "Sabitlenen sohbet güncellenemedi",
  },

  // Thread origin and unread markers
  threads: {
    unread: "Okunmadı",
    unreadLabel: "{title}, okunmadı",
    unreadLabelWithOrigin: "{origin}, {title}, okunmadı",
    origin: {
      schedule: "Zamanlanmış çalıştırma",
      fromProvider: (provider: string) => `Kaynak: ${provider}`,
      github: "GitHub’dan",
      extension: "Eklentiden",
      providers: {
        buzz: "Buzz",
        dingtalk: "DingTalk",
        discord: "Discord",
        feishu: "Feishu",
        github: "GitHub",
        qq: "QQ",
        slack: "Slack",
        telegram: "Telegram",
        wechat: "WeChat",
        wecom: "WeCom",
      },
    },
  },

  // Sidecar
  sidecar: {
    title: "Yan sohbet",
    open: "Yan sohbeti aç",
    close: "Yan sohbeti kapat",
    delete: "Yan sohbeti sil",
    deleteConfirm:
      "Bu yan sohbeti silmek istediğinizden emin misiniz? Bu işlem geri alınamaz. Yalnızca gizlemek için üst çubuktaki yan sohbet düğmesini kullanın.",
    deleteSuccess: "Yan sohbet silindi",
    deleteFailed: "Yan sohbet silinemedi.",
    addToConversation: "Konuşmaya ekle",
    askInSideChat: "Yan sohbette sor",
    reference: "Referans",
    selectedTextFragment: "{count} metin parçası seçildi",
    selectedTextFragments: "{count} metin parçası seçildi",
    clearReferences: "Seçili referansları temizle",
    emptyTitle: "Devam sorusu sor",
    emptyDescription: "Referans verilen metne dayalı bir devam sorusu sorun.",
    placeholder: "Daha ayrıntılı bir soru sorun…",
    send: "Gönder",
    sendFailed: "Yan sohbet mesajı gönderilemedi.",
    noContext: "Bağlam seçilmedi",
    continuing: "Bu yan sohbette devam et",
    selectionCrossesMessages:
      "Seçim birden çok mesajı kapsıyor. Alıntı yapmak için tek bir yanıttan metin seçin.",
  },

  // Channels
  channels: {
    title: "Kanallar",
    connect: "Bağlan",
    modify: "Değiştir",
    reconnect: "Yeniden bağlan",
    addConnection: "Bağlantı ekle",
    reconnectForNotifications: "Bildirimler için yeniden bağlan",
    unlinkMyAccount: "Hesabımın bağlantısını kaldır",
    accountUnlinked: "Hesap bağlantısı kaldırıldı",
    channelAdministration: "Kanal yönetimi",
    disableChannel: "Kanalı devre dışı bırak",
    disableTitle: (name: string) => `${name} kanalı devre dışı bırakılsın mı?`,
    disableDescription: (name: string) =>
      `Bu işlem ${name} botunu durdurur, çalışma ayarlarını kaldırır ve bu sunucuda bota bağlı tüm hesapların bağlantısını keser.`,
    adminSetupRequired: "Bir yöneticiden bu kanalı yapılandırmasını isteyin.",
    providerListUnavailable: "Kanal listesi yüklenemedi.",
    connectionListUnavailable: "Bağlı hesaplarınız yüklenemedi.",
    runtimeSaved: "Kanal ayarları kaydedildi",
    connected: "Bağlı",
    notConnected: "Bağlı değil",
    pending: "Beklemede",
    revoked: "Bağlantı kesildi",
    disabled: "Devre dışı",
    unconfigured: "Yapılandırılmadı",
    unavailable: "Kanal bağlantıları şu anda kullanılamıyor.",
    unavailableShort: "Kullanılamıyor",
    setupTitle: (name: string) => `${name} bağlantısı kur`,
    setupEditTitle: (name: string) => `${name} ayarlarını değiştir`,
    wechatQr: {
      restart: "Tekrar tara",
      restartHint:
        "WeChat’te bot ekranından çıktınız mı? Yeni bir QR koduyla tekrar başlayın.",
      restartKeepCommand:
        "Kopyaladığınız komut süresi dolana kadar geçerli kalır.",
      autoSave: "Onaydan sonra erişim belirteciniz otomatik kaydedilir.",
      verifyTitle: "WeChat’te gösterilen kodu girin",
      verifyDescription:
        "Bağlantıyı tamamlamak için telefonunuzdaki rakamları girin.",
      verifyLabel: "Eşleştirme kodu",
      verifySubmit: "Bağlantı işlemine devam et",
      verifying: "Doğrulanıyor…",
      network:
        "WeChat’e geçici olarak ulaşılamıyor. Otomatik olarak tekrar deneniyor…",
      invalid_response:
        "WeChat beklenmeyen bir yanıt verdi. QR kodunu yenileyip tekrar deneyin.",
      verification_rejected:
        "Kod eşleşmedi. Telefonunuzdaki rakamları kontrol edip tekrar deneyin.",
      verification_blocked:
        "Çok fazla hatalı deneme. Biraz bekleyip QR kodunu yenileyin.",
      already_bound:
        "WeChat bu botun zaten bağlı olduğunu bildiriyor. Pencereyi kapatıp bağlantıyı kontrol edin veya telefonunuzdan başka bir bot seçin.",
      saved: "Belirteç güvenle kaydedildi",
      savedDescription:
        "DeerFlow belirtecinizi sunucuya kaydetti ve WeChat kanalını başlattı.",
      bindTitle: "Son adım: hesabınızı bağlayın",
      bindDescription:
        "WeChat botunu DeerFlow hesabınıza bağlamak için bota bu komutu gönderin.",
      bindWaiting: "WeChat mesajınız bekleniyor…",
      bindLoading: "Hesap bağlantınız hazırlanıyor…",
      bindFailed:
        "Belirteciniz kaydedildi ancak hesap bağlama işlemi başlatılamadı. Tekrar deneyin.",
      bindExpired:
        "Bağlama kodunun süresi doldu. Yeni kod oluşturun. Tekrar taramanız gerekmez.",
      bindRetry: "Bağlama kodu oluştur",
      copyCommand: "Komutu kopyala",
      copied: "Kopyalandı",
      copyFailed: "Kopyalanamadı. Yukarıdaki komutu seçip kopyalayın.",
      connectedTitle: "WeChat bağlandı",
      connectedDescription: "Artık WeChat’te botunuza mesaj gönderebilirsiniz.",
      done: "Tamamlandı",

      login: "QR kodunu tara",
      manual: "Belirteç kullan",
      description: "WeChat’i DeerFlow çalışma alanınıza bağlayın.",
      loading: "QR kodu oluşturuluyor…",
      imageTitle: "WeChat giriş QR kodu",
      scan: "Kodu WeChat ile tarayıp telefonunuzdan onaylayın.",
      scanned: "Kod tarandı. Girişi telefonunuzdan onaylayın.",
      expired: "QR kodunun süresi doldu. Yeni kod oluşturun.",
      failed: "WeChat girişi başarısız oldu veya iptal edildi. Tekrar deneyin.",
      confirmed: "WeChat girişi onaylandı.",
      retry: "QR kodunu yenile",
      methodLabel: "Bağlantı yöntemi",
      tokenTitle: "Bot belirteciyle bağlan",
      tokenDescription:
        "Bağlanmak için mevcut WeChat iLink bot belirtecinizi yapıştırın.",
      tokenPlaceholder: "Bot belirtecinizi yapıştırın",
      tokenHint:
        "Belirteciniz yok mu? Telefonunuzla bağlanmak için “QR kodunu tara”yı seçin.",
      privacy: "Kimlik bilgileri yalnızca kendi sunucunuza kaydedilir.",
      waiting: "Tarama bekleniyor",
      scannedTitle: "Tarama tamamlandı",
      expiredTitle: "QR kodunun süresi doldu",
      failedTitle: "Bağlantı kurulamadı",
    },
    bindingCode: {
      description: (provider: string) =>
        `${provider} botunu DeerFlow hesabınıza bağlamak için bota bu komutu gönderin.`,
      loading: "Bağlama kodu oluşturuluyor…",
      copy: "Komutu kopyala",
      copied: "Kopyalandı",
      copyFailed: "Kopyalanamadı. Yukarıdaki komutu seçip kopyalayın.",
      expiresAt: (time: string) => `Geçerlilik sonu: ${time}`,
      waiting: (provider: string) => `${provider} mesajınız bekleniyor…`,
      checkConnections:
        "Komutu gönderdikten sonra Ayarlar bölümünden bağlantılarınızı kontrol edin.",
      connected: (provider: string) => `${provider} bağlandı`,
      done: "Tamamlandı",
      expired: "Bağlama kodunun süresi doldu.",
      newCode: "Yeni kod oluştur",
      failed: "Bağlama kodu oluşturulamadı.",
      tooManyCodes:
        "Çok fazla kullanılmamış kod var. Mevcut bir kodu kullanın veya sürelerinin dolması için yaklaşık 10 dakika bekleyin.",
      retry: "Tekrar dene",
    },
    setupDescription:
      "Bu sunucu işlemi için gereken değerleri girin. Değerler config.yaml dosyasına yazılmaz.",
    saveAndConnect: "Kaydet ve bağlan",
    saveChanges: "Değişiklikleri kaydet",
    descriptions: {
      buzz: "DeerFlow ajanınız üzerinden Buzz kanalları ve doğrudan mesajlar.",
      qq: "WebSocket üzerinden QQ doğrudan mesajları ve grup etiketlemeleri.",
      telegram: "DeerFlow botunuz üzerinden Telegram doğrudan mesajları.",
      slack: "Slack çalışma alanındaki mesajlar ve etiketlemeler.",
      discord: "DeerFlow botunuz üzerinden Discord sunucu mesajları.",
      feishu: "DeerFlow uygulamanız üzerinden Feishu ve Lark mesajları.",
      dingtalk: "DeerFlow botunuz üzerinden DingTalk Stream Push mesajları.",
      wechat: "DeerFlow botunuz üzerinden WeChat iLink mesajları.",
      wecom: "DeerFlow yapay zekâ botunuz üzerinden WeCom mesajları.",
    },
    scheduledUpdates: {
      supported:
        "Zamanlanmış görev güncellemeleri destekleniyor. Bildirim ayarlarından yönetebilirsiniz",
      supportedAfterConnect:
        "Zamanlanmış görev güncellemeleri destekleniyor. Bildirimleri yönetmek için bağlanın",
      unsupported:
        "Bu uygulamada henüz zamanlanmış görev güncellemeleri kullanılamıyor",
    },
  },

  // Page titles (document title)
  pages: {
    appName: "DeerFlow",
    chats: "Sohbetler",
    newChat: "Yeni sohbet",
    untitled: "Başlıksız",
  },

  // Tool calls
  toolCalls: {
    details: "Araç ayrıntıları",
    failed: "Başarısız",
    scheduleTaskPending: "Zamanlanmış görev işlemi",
    stopScheduledTaskPending: "Bu zamanlanmış görevi duraklat",
    toolName: "Araç adı",
    callId: "Çağrı kimliği",
    input: "Girdi",
    result: "Sonuç",
    error: "Hata",
    noResult: "Sonuç alınmadı",
    emptyResult: "Boş sonuç",
    truncated: "Önizleme kısaltıldı. Yalnızca görünen bölüm kopyalanır.",
    moreSteps: (count: number) => `${count} adım daha`,
    lessSteps: "Daha az adım",
    executeCommand: "Komut çalıştır",
    presentFiles: "Dosyaları sun",
    needYourHelp: "Yardımınız gerekiyor",
    useTool: (toolName: string) => `“${toolName}” aracını kullan`,
    searchFor: (query: string) => `“${query}” ara`,
    searchForRelatedInfo: "İlgili bilgileri ara",
    searchForRelatedImages: "İlgili görselleri ara",
    searchForRelatedImagesFor: (query: string) =>
      `“${query}” ile ilgili görselleri ara`,
    searchOnWebFor: (query: string) => `Web’de “${query}” ara`,
    viewWebPage: "Web sayfasını görüntüle",
    listFolder: "Klasörü listele",
    readFile: "Dosyayı oku",
    writeFile: "Dosyaya yaz",
    clickToViewContent: "Dosya içeriğini görmek için tıklayın",
    writeTodos: "Yapılacaklar listesini güncelle",
    skillInstallTooltip: "Beceriyi kur ve DeerFlow’un kullanımına aç",
    browserNavigate: (url: string) => `${url} adresini tarayıcıda aç`,
    browserNavigateGeneric: "Sayfayı tarayıcıda aç",
    browserClick: "Tarayıcıdaki öğeye tıkla",
    browserType: "Tarayıcıdaki alana yaz",
    browserSnapshot: "Tarayıcıda sayfayı oku",
    browserGetText: "Tarayıcıda sayfa metnini oku",
    browserBack: "Tarayıcıda geri git",
    browserScreenshot: "Tarayıcının ekran görüntüsünü al",
    browserClose: "Tarayıcıyı kapat",
    scheduleTaskCreate: "Görev zamanlandı",
    scheduleTaskUpdate: "Zamanlanmış görev güncellendi",
    scheduleTaskList: "Zamanlanmış görevler kontrol edildi",
    scheduleTaskPause: "Zamanlanmış görev duraklatıldı",
    scheduleTaskResume: "Zamanlanmış görev sürdürüldü",
    scheduleTaskDelete: "Zamanlanmış görev silindi",
    scheduleTaskNote: "Zamanlanmış görev için not kaydedildi",
    scheduleTaskTrial: "Deneme çalıştırması başlatıldı",
    scheduleTaskGeneric: "Zamanlanmış görevler yönetildi",
    scheduleTaskFailed: "Zamanlanmış görev değişikliği uygulanamadı",
    stopScheduledTask:
      "Bu zamanlanmış görev duraklatıldı (çalıştırma bitince uygulanır)",
  },

  humanInput: {
    answered: "Yanıtlandı",
    pending: "Gönderiliyor…",
    readOnly: "Salt okunur",
    otherLabel: "Diğer yanıt",
    otherPlaceholder: "Başka bir yanıt yazın…",
    submit: "Gönder",
    emptyError: "Göndermeden önce yanıt girin.",
    requiredError: "Göndermeden önce tüm zorunlu alanları doldurun.",
    requiredA11yLabel: "zorunlu",
    selectPlaceholder: "Seçin…",
    answeredValue: (value: string) => `Yanıt: ${value}`,
    approval: {
      modeLabel: "Araç izinleri",
      modeAsk: "Sor",
      modeAuto: "Otomatik",
      modeFull: "Tam erişim",
      askDescription: "Onay gerektiren işlemlerden önce sor.",
      autoDescription:
        "Her işlemi otomatik incele. Risk veya yetkilendirme konusunda karar vermem gerektiğinde sor.",
      fullDescription:
        "İşlem onaylarını atla. Dağıtım kısıtlamaları ve hesap izinleri geçerli kalır.",
      approveThread: "Bu sohbet için izin ver",
      grantScope:
        "Yalnızca bu araç ve tam olarak bu bağımsız değişkenler için geçerlidir. Araç izinlerinden geri alabilirsiniz.",
      editArguments: "Bağımsız değişkenleri düzenle",
      fullArguments: "Tüm bağımsız değişkenler",
      invalidArguments:
        "Geçerli bir JSON nesnesi girin. Sunucu ayrıca araç şemasını doğrular.",
      revokeGrants: "Sohbet onaylarını geri al",
      grantsRevoked: "Sohbet onayları geri alındı",
      childApproval: "Bir alt ajan onayınızı bekliyor.",
      title: "Araç onayı gerekli",
      description:
        "Devam etmeden önce her işlemi inceleyin. Uzun değerler ekranda kısaltılabilir ancak görünmeyen içerik de eksiksiz çalıştırılır. Onay verirseniz sistem aracı çalıştırmayı dener. Diğer kontroller geçerliliğini korur.",
      waiting: "Onay bekliyor",
      loading: "Onay ayrıntıları yükleniyor…",
      loadFailed:
        "Onay ayrıntıları yüklenemedi. Konuşma hâlâ onay bekliyor. Devam etmeden önce ayrıntıları yeniden yükleyin.",
      reload: "Onay ayrıntılarını yeniden yükle",
      approve: "Onayla",
      reject: "Reddet",
      approveAll: "Tümünü onayla",
      rejectAll: "Tümünü reddet ve bitir",
      submitDecisions: "Kararları gönder",
      reasonLabel: "Ret nedeni (isteğe bağlı)",
      reasonPlaceholder:
        "Ajana bu araçları neden çalıştırmaması gerektiğini açıklayın…",
      submitFailed:
        "Onay gönderilemedi. Kararlarınızı gözden geçirip tekrar deneyin.",
      submitTimeout:
        "Onay gönderimi zaman aşımına uğrayıp durduruldu. Kararlarınızı gözden geçirip tekrar deneyin.",
      featureDisabled:
        "Araç onayı artık devre dışı. Yine de tümünü reddedip güvenle bitirebilirsiniz.",
      noPending:
        "Bu onay artık beklemede değil. Tekrar denemeden önce konuşmayı yeniden yükleyin.",
    },
  },

  // Subtasks
  uploads: {
    status: {
      pending: "Gönderilmeye hazır",
      uploading: "Yükleniyor…",
      uploaded: "Yüklendi",
      failed: "Yükleme başarısız oldu",
      cancelled: "İptal edildi",
    },
    cancelUpload: "Yüklemeyi iptal et",
    retryUpload: "Yüklemeyi tekrar dene",
    notReady:
      "Ekler hazır değil. Yüklenemeyen dosyaları tekrar yükleyin veya kaldırın, ardından yeniden gönderin.",
    attachment: "Ek",
    image: "Görsel",
    removeAttachment: (filename) => `Eki kaldır: ${filename}`,
    uploading: "Yükleniyor…",
    uploadingFiles: "Dosyalar yükleniyor, lütfen bekleyin…",
    limitsHint: (maxFiles: number, maxFileSize: string, maxTotalSize: string) =>
      `Ek ekleyin (en fazla ${maxFiles} dosya, dosya başına ${maxFileSize}, toplam ${maxTotalSize}). Çoğu yaygın dosya türü desteklenir. Önce macOS .app paketlerini sıkıştırın.`,
    filesTooLarge: (files: string, maxFileSize: string) =>
      `Dosya başına ${maxFileSize} sınırını aşan şu dosyalar eklenmedi: ${files}.`,
    tooManyFiles: (count: number, maxFiles: number) =>
      `${count} dosya eklenmedi. Bir kerede en fazla ${maxFiles} dosya ekleyebilirsiniz.`,
    totalSizeTooLarge: (count: number, maxTotalSize: string) =>
      `${count} dosya eklenmedi. Eklerin toplam boyutu en fazla ${maxTotalSize} olabilir.`,
  },

  subtasks: {
    subtask: "Alt görev",
    executing: (count: number) =>
      count === 1
        ? "Alt görev yürütülüyor"
        : `${count} alt görev paralel yürütülüyor`,
    in_progress: "Alt görev çalışıyor",
    completed: "Alt görev tamamlandı",
    failed: "Alt görev başarısız oldu",
  },

  // Token Usage
  tokenUsage: {
    title: "Token kullanımı",
    label: "Tokenlar",
    input: "Girdi",
    output: "Çıktı",
    total: "Toplam",
    view: "Görünüm",
    unavailable:
      "Henüz token kullanımı yok. Kullanım yalnızca başarılı bir model yanıtında sağlayıcı usage_metadata döndürdüğünde görünür.",
    unavailableShort: "Kullanım bilgisi dönmedi",
    collecting: "Tokenlar sayılıyor",
    note: "Üst çubuktaki toplam, kayıtlı konuşma kullanımına devam eden akışta görünen kullanımı ekler. Tur başına kullanım ve hata ayıklama verileri yalnızca görünür mesajlardan alınır. Toplamlar sağlayıcının faturalandırma sayfasından farklı olabilir.",
    presets: {
      off: "Kapalı",
      summary: "Özet",
      perTurn: "Tur başına",
      debug: "Hata ayıklama",
    },
    presetDescriptions: {
      off: "Üst çubukta ve konuşmada token kullanımını gizle.",
      summary: "Üst çubukta yalnızca mevcut konuşmanın toplamını göster.",
      perTurn:
        "Üst çubukta toplamı ve her asistan turunda bir token özeti göster.",
      debug:
        "Üst çubukta toplamı ve adım düzeyinde token hata ayıklama ayrıntılarını göster.",
    },
    finalAnswer: "Son yanıt",
    stepTotal: "Adım toplamı",
    sharedAttribution: "Bu adımdaki birden fazla işlem arasında paylaşılıyor",
    subagent: (description: string) => `Alt ajan: ${description}`,
    startTodo: (content: string) => `İşe başla: ${content}`,
    completeTodo: (content: string) => `İşi tamamla: ${content}`,
    updateTodo: (content: string) => `İşi güncelle: ${content}`,
    removeTodo: (content: string) => `İşi kaldır: ${content}`,
  },

  contextUsage: {
    label: "Bağlam",
    title: "Bağlam penceresi",
    badgeAriaLabel: (percentage: string) =>
      `Bağlam penceresi %${percentage} dolu`,
    breakdownTitle: "Bağlam dağılımı",
    ringAriaLabel: (percentage: string) =>
      `Bağlam dağılımı, pencerenin %${percentage} kadarı kullanıldı`,
    ringAriaLabelNoWindow: (tokens: string) =>
      `Bağlam dağılımı, ${tokens} token kullanıldı`,
    ringAriaLabelEmpty: "Bağlam dağılımı, henüz veri yok",
    usedOfWindow: (used: string, total: string) =>
      `${used} / ${total} kullanıldı`,
    usedOnly: (used: string) => `${used} token kullanıldı`,
    remaining: (remaining: string) => `${remaining} kaldı`,
    shareOfWindow: "Bağlam penceresindeki payı",
    shareOfUsed: "Kullanılan tokenlar içindeki payı",
    empty: "Henüz dağılım verisi yok. Mesaj gönderdiğinizde kaydedilecek.",
    categories: {
      systemPrompt: "Sistem istemi",
      tools: "Araçlar",
      skills: "Beceriler",
      memoryContext: "Bellek ve bağlam",
      conversation: "Konuşma",
    },
    subcategories: {
      builtinTools: "Yerleşik",
      mcpTools: "MCP",
      memory: "Bellek",
      taskState: "Görev durumu",
      otherInjection: "Ek sistem bilgileri",
      conversationMessages: "Mesajlar",
      toolResults: "Araç sonuçları",
    },
  },

  // Shortcuts
  workspaceSearch: {
    title: "Konuşmalarda ara",
    description: "Konuşma ve mesaj bulun veya komut çalıştırın.",
    placeholder: "Başlıklarda ve mesajlarda ara…",
    open: "Ara",
    all: "Tümü",
    threads: "Konuşmalar",
    messages: "Mesajlar",
    includeArchived: "Arşivlenenleri dahil et",
    archived: "Arşivlendi",
    recent: "Son konuşmalar",
    searching: "Aranıyor…",
    indexing:
      "Mesaj araması hazırlanıyor… Sonuçlar kısa süre içinde burada görünecek.",
    unavailable:
      "Bu kurulumda mesaj araması kullanılamıyor. Konuşma başlıklarında arama yapabilirsiniz.",
    unsupported: "Bu görünümde arama kullanılamıyor.",
    error: "Arama tamamlanamadı. Tekrar deneyin.",
    empty:
      "Eşleşme yok. Başka bir anahtar kelime deneyin veya arşivlenmiş konuşmaları dahil edin.",
    more: "Daha fazla sonuç göster",
    retry: "Tekrar dene",
    hint: "↑ ↓ gezin · Enter aç · > komutlar",
    user: "Siz",
    assistant: "Asistan",
    context: "Mesaj bağlamı",
    returnToLatest: "Son mesajlara dön",
    loadingContext: "Mesaj bağlamı yükleniyor…",
    messageUnavailable:
      "Bu mesaj artık kullanılamıyor. Güncel geçmişi görmek için konuşmaya dönün.",
    matchedMessage: "Bulunan mesaj",
    earlier: "Önceki mesajlar",
    later: "Sonraki mesajlar",
    untitled: "Başlıksız konuşma",
  },
  shortcuts: {
    searchActions: "İşlemlerde ara…",
    noResults: "Sonuç bulunamadı.",
    actions: "İşlemler",
    keyboardShortcuts: "Klavye kısayolları",
    keyboardShortcutsDescription:
      "Klavye kısayollarıyla DeerFlow’da daha hızlı gezinin.",
    openCommandPalette: "Komut paletini aç",
    toggleSidebar: "Kenar çubuğunu aç/kapat",
  },

  // Settings
  settings: {
    title: "Ayarlar",
    description:
      "DeerFlow’un görünümünü ve davranışını kendinize göre ayarlayın.",
    models: {
      connectionSettings: "Bağlantı ayarları",
      importTitle: "Modelleri getir ve ekle",
      importDescription:
        "Sağlayıcı kataloğunu getirin, modelleri seçin, test edip ekleyin. Sağlayıcı her test için ücret alabilir. Yalnızca akışlı araç çağrısı testini geçen modeller etkinleştirilir.",
      savedConnection: "Kayıtlı bağlantı kullan",
      newConnection: "Yeni bağlantı",
      fetchModels: "Modelleri getir",
      searchModels: "Model ara…",
      selectVisible: "Görünenleri seç",
      clearSelection: "Seçimi temizle",
      alreadyConfigured: "Zaten yapılandırılmış",
      noCatalogResults:
        "Eşleşen model yok. Başka bir arama deneyin veya modeli elle ekleyin.",
      catalogTruncated:
        "Katalog 2.000 model veya 20 sayfayla sınırlandırıldı. Diğer model kimliklerini elle ekleyebilirsiniz.",
      discovery_unsupported:
        "Bu uç nokta model keşfini desteklemiyor. Model kimliğini elle ekleyin.",
      discovery_failed:
        "Katalog alınamadı. Bağlantıyı kontrol edip tekrar deneyin.",
      importUncertain:
        "Sonuç doğrulanmadı. Modelin kaydedilip kaydedilmediğini kontrol etmek için tekrar deneyin.",
      importStopped:
        "Durduruldu. Tamamlanan modeller kaydedildi. Son isteğin durumunu doğrulamak için tekrar deneyin.",
      stopImport: "Durdur",
      closeCatalog: "Tamamlandı",
      catalogCount: (visible, total, selected) =>
        `${visible} / ${total} model · ${selected} seçili`,
      testAndAdd: (count) => `Test et ve ekle (${count})`,
      title: "Modeller",
      description:
        "Kullanıcılara sunulan ortak modelleri yönetin. Sunucu yapılandırmasındaki modeller salt okunurdur.",
      adminOnly:
        "Ortak modelleri yalnızca yöneticiler yönetebilir. Bu özellik demoda kullanılamaz.",
      add: "Model ekle",
      loading: "Modeller yükleniyor…",
      failed: "İstek tamamlanamadı.",
      reload: "Yeniden yükle",
      empty: "Yapılandırılmış model yok.",
      yaml: "Sunucu yapılandırması · salt okunur",
      enabled: "Etkin",
      disabled: "Devre dışı",
      conflict: "Bu ad sunucu yapılandırması için ayrılmıştır.",
      edit: "Modeli düzenle",
      enable: "Etkinleştir",
      disable: "Devre dışı bırak",
      formDescription:
        "Sağlayıcı seçip API anahtarını ve model kimliğini girin. Test, kısa bir akışlı araç çağrısı isteği gönderir. Sağlayıcı bunun için ücret alabilir.",
      provider: "Sağlayıcı",
      name: "Benzersiz ad",
      displayName: "Görünen ad",
      endpoint: "Temel URL",
      modelId: "Model kimliği",
      keepKey: "Kayıtlı anahtarı korumak için boş bırakın",
      optionalKey:
        "Kimlik doğrulaması gerektirmeyen uç noktalar için isteğe bağlı",
      clearKey: "Kayıtlı API anahtarını kaldır",
      contextWindow: "Bağlam penceresi (isteğe bağlı)",
      maxTokens: "Çıktı tokenı üst sınırı (isteğe bağlı)",
      vision: "Görsel girdiyi destekler",
      cancel: "İptal",
      test: "Bağlantıyı test et",
      working: "İşleniyor…",
      save: "Kaydet",
      saved: "Model kaydedildi",
      success: "Akış ve araç çağrısı testi başarılı.",
      tool_call_missing:
        "Uç nokta yanıt verdi ancak araç çağrısı döndürmedi. Modelin araç desteğini kontrol edin.",
      connection_failed:
        "Bağlantı testi başarısız oldu. Uç noktayı, kimlik bilgilerini, model kimliğini, akış ve araç desteğini kontrol edin.",
      customProvider: "Özel OpenAI uyumlu sağlayıcı",
      apiKey: "API anahtarı",
      advanced: "Gelişmiş ayarlar",
      providerDefault: "Sağlayıcı varsayılanı",
      requiredKey: "Sağlayıcının API anahtarını girin",
      providerChanged:
        "Bağlantı değişti. Yeni bir API anahtarı girin. Kayıtlı anahtar tekrar kullanılmayacak.",
      missing_api_key:
        "Bu sağlayıcı API anahtarı gerektiriyor. Bir anahtar girin veya anahtarı temizlemeden önce modeli devre dışı bırakın.",
      authentication_failed:
        "Kimlik doğrulanamadı. API anahtarını ve sağlayıcı bölgesini veya planını kontrol edin.",
      response_limit: "Test yanıtı güvenli çıktı sınırını aştı.",
      revisionConflict:
        "Model değişti veya adı ayrılmış. Listeyi yenileyip düzenleyiciyi tekrar açın. Taslağınız korundu.",
      keyOrCapabilities:
        "API anahtarını ve özel yetenek ayarlarını kontrol edin. Hazır modellerin anahtarını kaldırmadan önce modeli devre dışı bırakın.",
      invalidModel:
        "Geçersiz model yapılandırması. Sağlayıcıyı, model kimliğini ve gelişmiş ayarları kontrol edin.",
    },
    users: {
      title: "Kullanıcı yönetimi",
      description:
        "Bu sistemdeki hesapların girişini askıya alın veya yeniden açın. Devre dışı bırakılan hesap tüm kimlik doğrulama yöntemlerinde reddedilir ve etkin oturumları hemen sona erer.",
      adminOnly:
        "Kullanıcıları yalnızca yöneticiler yönetebilir. Bu özellik demoda kullanılamaz.",
      loading: "Kullanıcılar yükleniyor…",
      failed: "Kullanıcılar yüklenemedi.",
      reload: "Yeniden yükle",
      empty: "Henüz kullanıcı yok.",
      email: "E-posta",
      role: "Rol",
      status: "Durum",
      active: "Etkin",
      disabled: "Devre dışı",
      disable: "Devre dışı bırak",
      enable: "Etkinleştir",
      updateFailed: "Hesap güncellenemedi.",
    },
    sections: {
      models: "Modeller",
      users: "Kullanıcılar",
      account: "Hesap",
      appearance: "Görünüm",
      channels: "Kanallar",
      memory: "Bellek",
      subagents: "Alt ajanlar",
      notification: "Bildirim",
      about: "Hakkında",
    },
    memory: {
      title: "Bellek",
      description:
        "DeerFlow arka planda konuşmalarınızdan otomatik olarak öğrenir. Bellekteki bilgiler sizi daha iyi anlamasına ve daha kişisel bir deneyim sunmasına yardımcı olur.",
      empty: "Görüntülenecek bellek verisi yok.",
      rawJson: "Ham JSON",
      exportButton: "Belleği dışa aktar",
      exportSuccess: "Bellek dışa aktarıldı",
      importButton: "Belleği içe aktar",
      importConfirmTitle: "Bellek içe aktarılsın mı?",
      importConfirmDescription:
        "Seçilen JSON yedeği mevcut belleğinizin üzerine yazılacak.",
      importFileLabel: "Seçilen dosya",
      importInvalidFile:
        "Seçilen bellek dosyası okunamadı. Dışa aktarılmış geçerli bir JSON dosyası seçin.",
      importSuccess: "Bellek içe aktarıldı",
      manualFactSource: "Elle",
      addFact: "Bilgi ekle",
      addFactTitle: "Belleğe bilgi ekle",
      editFactTitle: "Bellekteki bilgiyi düzenle",
      addFactSuccess: "Bilgi oluşturuldu",
      editFactSuccess: "Bilgi güncellendi",
      clearAll: "Tüm belleği temizle",
      clearAllConfirmTitle: "Tüm bellek temizlensin mi?",
      clearAllConfirmDescription:
        "Kayıtlı tüm özet ve bilgiler kaldırılacak. Bu işlem geri alınamaz.",
      clearAllSuccess: "Tüm bellek temizlendi",
      factDeleteConfirmTitle: "Bu bilgi silinsin mi?",
      factDeleteConfirmDescription:
        "Bu bilgi bellekten hemen kaldırılacak. Bu işlem geri alınamaz.",
      factDeleteSuccess: "Bilgi silindi",
      factContentLabel: "İçerik",
      factCategoryLabel: "Kategori",
      factConfidenceLabel: "Güven düzeyi",
      factContentPlaceholder: "Belleğe kaydetmek istediğiniz bilgiyi açıklayın",
      factCategoryPlaceholder: "bağlam",
      factConfidenceHint: "0 ile 1 arasında bir sayı kullanın.",
      factSave: "Bilgiyi kaydet",
      factValidationContent: "Bilgi içeriği boş olamaz.",
      factValidationConfidence:
        "Güven düzeyi 0 ile 1 arasında bir sayı olmalıdır.",
      noFacts: "Henüz kayıtlı bilgi yok.",
      summaryReadOnly:
        "Özet bölümleri şimdilik salt okunur. Bilgileri tek tek ekleyebilir, düzenleyebilir, silebilir veya tüm belleği temizleyebilirsiniz.",
      memoryFullyEmpty: "Henüz belleğe kayıt yapılmadı.",
      factPreviewLabel: "Silinecek bilgi",
      searchPlaceholder: "Bellekte ara",
      filterAll: "Tümü",
      filterFacts: "Bilgiler",
      filterSummaries: "Özetler",
      noMatches: "Bellekte eşleşme bulunamadı.",
      markdown: {
        overview: "Genel bakış",
        userContext: "Kullanıcı bağlamı",
        work: "İş",
        personal: "Kişisel",
        topOfMind: "Gündem",
        cognitiveStyle: "Düşünme tarzı",
        historyBackground: "Geçmiş",
        recentMonths: "Son aylar",
        earlierContext: "Önceki bağlam",
        longTermBackground: "Uzun vadeli geçmiş",
        updatedAt: "Güncelleme zamanı",
        facts: "Bilgiler",
        empty: "(boş)",
        table: {
          category: "Kategori",
          confidence: "Güven düzeyi",
          confidenceLevel: {
            veryHigh: "Çok yüksek",
            high: "Yüksek",
            normal: "Normal",
            unknown: "Bilinmiyor",
          },
          content: "İçerik",
          source: "Kaynak",
          unknown: "Bilinmiyor",
          createdAt: "Oluşturma zamanı",
          view: "Görüntüle",
        },
      },
    },
    appearance: {
      themeTitle: "Tema",
      themeDescription:
        "Arayüzün cihaz ayarlarını izlemesini veya sabit kalmasını seçin.",
      system: "Sistem",
      light: "Açık",
      dark: "Koyu",
      systemDescription: "İşletim sistemi tercihini otomatik olarak izle.",
      lightDescription: "Gündüz kullanımı için yüksek kontrastlı açık renkler.",
      darkDescription: "Odaklanmak için parlamayı azaltan koyu renkler.",
      languageTitle: "Dil",
      languageDescription:
        "Arayüz dilini ve yanıtlar için tercih ettiğiniz dili seçin.",
    },
    tools: {
      adminRequired: "MCP araçlarını yönetmek için yönetici yetkisi gerekir.",
      empty: "Yapılandırılmış MCP aracı yok.",
      addServer: "Sunucu ekle",
      addServerDescription:
        "MCP sunucusunun yayımladığı JSON tanımını yapıştırın. Sunucu eşlemesini doğrudan veya `mcpServers` içinde verebilirsiniz. Mevcut adlarda değişiklik yapmak için Düzenle’yi kullanın.",
      addServerPlaceholder: `{
  "mcpServers": {
    "my-server": {
      "command": "npx",
      "args": ["-y", "@my-org/my-mcp-server"]
    }
  }
}`,
      serverDefinitionLabel: "MCP sunucusu JSON tanımı",
      definitionEmpty: "Bir MCP sunucusu tanımı yapıştırın.",
      definitionInvalidJson: "Geçerli JSON girin.",
      definitionRootNotObject:
        "Bir veya daha fazla MCP sunucusunu tanımlayan bir JSON nesnesi girin.",
      definitionNoServers: "Tanımda MCP sunucusu bulunamadı.",
      definitionServerNotObject:
        "“{name}” sunucusunun yapılandırması bir JSON nesnesi olmalıdır.",
      editServer: "MCP sunucusunu düzenle",
      editServerDescription:
        "“{name}” için JSON tanımının tamamını düzenleyin. Sunucu adı sabittir. Adını değiştirmek için yeni bir sunucu ekleyip bunu kaldırın.",
      editSingleServer: "Her seferinde yalnızca bir MCP sunucusunu düzenleyin.",
      editServerNameMismatch:
        "Düzenlerken mevcut “{name}” sunucu adını koruyun.",
      serverAlreadyExists:
        "“{name}” MCP sunucusu zaten var. Düzenle’yi kullanın.",
      removeServer: "MCP sunucusunu kaldır",
      removeServerDescription:
        "“{name}” MCP yapılandırmasından kaldırılsın mı? Ajanlar artık bu sunucunun araçlarını kullanamayacak.",
      unnamedServer: "(boş ad)",
    },
    subagents: {
      title: "Alt ajanlar",
      description:
        "Ana ajanın ve izin verilen özel ajanların sınırları belirli görevleri devredebileceği, tekrar kullanılabilir çalışanlar.",
      executionNote:
        "Her çağrı, kalıcı sohbet veya bellek olmadan yeni bir geçici bağlam başlatır ve kullanıcıya ek soru soramaz. Sistem istemi davranışı değiştirir. Yetenekleri araçlar ve beceriler sağlar.",
      adminNote:
        "Kataloğu görüntüleyebilirsiniz. Yalnızca yöneticiler alt ajan ekleyebilir, düzenleyebilir, etkinleştirebilir veya silebilir.",
      create: "Alt ajan ekle",
      empty: "Kullanılabilir alt ajan yok.",
      sourceBuiltin: "Yerleşik",
      sourceConfig: "config.yaml",
      sourceManaged: "Yönetilen",
      conflict: "Ad çakışması nedeniyle çalışma ortamına alınmadı",
      overridden:
        "Bazı çalışma ayarları yerine config.yaml değerleri kullanılıyor",
      createTitle: "Yönetilen alt ajan ekle",
      editTitle: "Yönetilen alt ajanı düzenle",
      name: "Ad",
      nameHint: "Yalnızca harf, rakam ve kısa çizgi kullanın.",
      displayName: "Görünen ad",
      descriptionLabel: "Görev devri açıklaması",
      systemPrompt: "Sistem istemi",
      model: "Model",
      inheritModel: "Çağırandan devral",
      tools: "İzin verilen araçlar (virgülle ayırın)",
      skills: "Beceriler (virgülle ayırın)",
      listModeAll: "Kullanılabilir tümünü devral",
      listModeNone: "Hiçbirine izin verme",
      listModeSelected: "Seçili adlara izin ver",
      listNamesPlaceholder: "Virgülle ayrılmış adlar",
      maxTurns: "En fazla tur sayısı",
      timeout: "Zaman aşımı (saniye)",
      created: "Alt ajan oluşturuldu",
      saved: "Alt ajan kaydedildi",
      deleted: "Alt ajan silindi",
      deleteConfirm:
        "Yönetilen bu alt ajan silinsin mi? Özel ajanlar bu ada referans vermeye devam edebilir. Aynı adı tekrar oluşturmak bu bağlantıları yeniden kurar. Silme işlemi geri alınamaz.",
      bindingTitle: "Alt ajan erişimi",
      bindingDescription:
        "Bu özel ajanın çağırabileceği alt ajanları seçin. Bu kısıtlamayı sunucu uygular.",
      allAllowed: "Etkin tüm alt ajanlar",
      noneAllowed: "Alt ajan yok",
      selectedAllowed: "Seçili alt ajanlar",
      missing: "Eksik veya kullanılamıyor. Kaldırmak için seçimi kaldırın",
    },
    channels: {
      title: "Kanallar",
      description:
        "Tarayıcı dışından DeerFlow’a mesaj gönderebilen anlık mesajlaşma hesaplarını bağlayın.",
      disabled:
        "Bu sunucuda kanal bağlantıları etkin değil. Bir yöneticiden channel_connections ayarını etkinleştirmesini isteyin.",
    },
    integrations: {
      title: "Entegrasyonlar",
      description:
        "Ajanların doğrudan kullanabilmesi için üçüncü taraf araçlarını ve iş platformlarını bağlayın.",
      refresh: "Yenile",
      install: "Kur",
      reinstall: "Yeniden kur",
      installing: "Kuruluyor…",
      ready: "Hazır",
      pending: "Beklemede",
      available: "Kullanılabilir",
      unavailable: "Kullanılamıyor",
      connected: "Bağlı",
      loadFailed: "Entegrasyon durumu yüklenemedi",
      adminRequired: "Entegrasyon kurmak için yönetici yetkisi gerekir.",
      lark: {
        title: "Lark / Feishu CLI",
        description:
          "Resmî Lark/Feishu ajan becerilerini kurun ve yetkilendirme sonrasında ajanların Lark kullanmasını sağlayın.",
        skillPack: "Beceri paketi",
        gatewayCli: "Gateway CLI",
        auth: "Kimlik doğrulama",
        sandboxRuntime: "Yalıtılmış çalışma ortamı",
        sandboxRuntimeInitContainer: "Başlatma konteyneri sağlıyor",
        sandboxRuntimeBroker: "Aracı yardımcı konteyner sağlıyor",
        sandboxRuntimeGatewayDownload: "Ağ geçidi sağlıyor",
        sandboxRuntimeNotReady:
          "Hazır değil · sohbet sırasında lark-cli eksik olabilir",
        notInstalled: "Kurulu değil",
        skillsInstalled: (installed, expected) =>
          `${installed}/${expected} beceri kuruldu`,
        installedVersion: (version) => `Kurulu sürüm: ${version}`,
        updateAvailable: (version) =>
          `Güncelleme var: ${version}. Yönetici yeniden kurduğunda yönetilen Gateway CLI ve beceri paketi güncellenir`,
        runtimeVersionMismatch:
          "Beceri paketi sürümü ile Gateway ortamındaki lark-cli sürümü farklı. Yönetici yeniden kurduğunda yönetilen Gateway CLI güncellenmeye ve beceri paketiyle eşleştirilmeye çalışılır",
        authNotConfigured: "Bağlı değil",
        authConfigured:
          "Kimlik bilgileri ayarlandı (hizmet üzerinden doğrulanmadı)",
        authConfiguredFor: (user) =>
          `${user} · kimlik bilgileri ayarlandı (hizmet üzerinden doğrulanmadı)`,
        connect: "Lark’ı bağla",
        authStarting: "Bağlantı açılıyor…",
        checkingConnection: "Bağlantı kontrol ediliyor…",
        connectedAction: "Lark’ı yeniden bağla",
        requestPermissions: "İzin iste",
        alreadyConnected:
          "Lark zaten bağlı. Yetki süresi dolarsa durumu yenileyip yeniden bağlanın.",
        changeAppButton: "Lark uygulamasını değiştir",
        changeAppTitle: "Farklı bir Lark uygulamasına geç",
        changeAppDescription:
          "DeerFlow hesabınızı farklı bir Lark/Feishu uygulamasına bağlayın. Bu değişiklik yalnızca sizin hesabınızı etkiler. Diğer kullanıcılar etkilenmez.",
        changeAppIdLabel: "Uygulama kimliği",
        changeAppSecretLabel: "Uygulama gizli anahtarı",
        changeAppAuthResetNote:
          "Geçiş yaptığınızda önceki uygulamanın yetkisi iptal edilir. Ardından yeni uygulamayı yetkilendirirsiniz.",
        changeAppSubmit: "Uygulamayı değiştir",
        changeAppReRegister: "Tarayıcıda yeniden kaydol",
        changeAppSwitched:
          "Lark uygulaması değiştirildi. Yeni uygulamayı yetkilendirmek için yeniden bağlanın.",
        brandFeishu: "Feishu",
        brandLark: "Lark",
        connectionStarted: "Bağlantı açıldı",
        connectionReady: "Bağlantı hazır. Yetkilendirme açılıyor…",
        authStarted:
          "Yetkilendirme sayfası açıldı. DeerFlow işlemin tamamlandığını otomatik algılayacak.",
        authorizationStillPending:
          "Yetkilendirme henüz tamamlanmadı. İşlemi tarayıcıda bitirin. DeerFlow otomatik kontrolü sürdürüyor. Sayfa güncellenmezse “Yetkilendirmeyi tamamladım”a tıklayabilirsiniz.",
        permissionTitle: "Yetki kapsamı",
        permissionDescription:
          "DeerFlow varsayılan olarak yalnızca temel oturum açma işlemini tamamlar ve iş uygulamaları için izin istemez. Gereken alanları buradan seçin. Bağlı kullanıcılar yeniden yetki vererek kapsamı genişletebilir. Önceki izinler korunur.",
        authDomains: {
          calendar: {
            label: "Takvim",
            description:
              "Etkinlikler, uygunluk, katılım yanıtları ve toplantı odası planlama.",
          },
          im: {
            label: "Mesajlaşma",
            description:
              "Mesaj gönderme ve yanıtlama, grup sohbetlerini yönetme, geçmişte arama, medya indirme.",
          },
          docs: {
            label: "Belgeler",
            description: "Belge oluşturma, okuma, güncelleme ve arama.",
          },
          drive: {
            label: "Drive",
            description:
              "Dosya yükleme ve indirme, belgelerde ve wiki’de arama, yorumları yönetme.",
          },
          sheets: {
            label: "Sheets",
            description:
              "Elektronik tabloları okuma, yazma, veri ekleme, arama ve dışa aktarma.",
          },
          base: {
            label: "Base",
            description:
              "Bitable tabloları, alanları, kayıtları, görünümleri, panoları ve iş akışları.",
          },
          wiki: {
            label: "Wiki",
            description: "Bilgi alanları, düğümler ve wiki belgeleri.",
          },
          task: {
            label: "Görevler",
            description:
              "Görevler, görev listeleri, alt görevler, yorumlar ve hatırlatıcılar.",
          },
          mail: {
            label: "Posta",
            description:
              "Göz atma, arama, okuma, gönderme, yanıtlama, iletme ve taslak yönetimi.",
          },
          vc: {
            label: "Toplantılar",
            description: "Toplantı bilgileri, tutanak dosyaları ve kayıtlar.",
          },
          minutes: {
            label: "Tutanaklar",
            description: "Toplantı tutanakları ve konuşma dökümleri.",
          },
          note: {
            label: "Notlar",
            description: "Toplantı notları ve ilgili içerikler.",
          },
          slides: {
            label: "Slaytlar",
            description: "Sunumlar ve slayt içerikleri.",
          },
          markdown: {
            label: "Markdown",
            description:
              "Drive’daki yerel .md dosyalarını oluşturma, getirme, kısmen güncelleme ve üzerlerine yazma.",
          },
          mindnotes: {
            label: "Zihin haritası notları",
            description: "Zihin haritası notlarının içeriği.",
          },
          contact: {
            label: "Kişiler",
            description:
              "Kullanıcıları ad, e-posta veya telefonla bulma ve profilleri okuma.",
          },
          approval: {
            label: "Onay",
            description:
              "Onay görevlerini sorgulama ve işleme, istekleri iptal etme ve bilgi için iletme.",
          },
          attendance: {
            label: "Devam takibi",
            description: "Kişisel işe giriş kayıtlarını sorgulama.",
          },
          okr: {
            label: "OKR",
            description:
              "Hedefler, temel sonuçlar, uyum, göstergeler ve ilerleme.",
          },
          event: {
            label: "Olaylar",
            description:
              "Gerçek zamanlı platform olaylarına abone olma ve olayları işleme.",
          },
          apps: {
            label: "Uygulamalar",
            description:
              "Spark/Miaoda uygulamaları oluşturma, site yayımlama ve erişim kapsamını yönetme.",
          },
          all: {
            label: "Tümü",
            description:
              "lark-cli tarafından desteklenen tüm iş alanları için izin isteyin. Yalnızca hangi iznin eksik olduğu belirsizse kullanın.",
          },
        },
        customScopeLabel: "Tam OAuth kapsamı",
        customScopePlaceholder: "Ör. calendar:calendar.event:read",
        customScopeDescription:
          "Gelişmiş: Hata mesajında eksik bir kapsam belirtiliyorsa buraya yapıştırın. Örnekler: calendar:calendar.event:read, calendar:calendar.free_busy:read.",
        openConnectionLinkTitle: "Lark bağlantısına devam et",
        openConnectionLinkDescription:
          "İlk bağlantıda Lark bir defalık tarayıcı onayı ister. Aşağıdaki bağlantıyı açıp işlemi tamamlayın ve yetkilendirmeye devam etmek için buraya dönün.",
        openAuthLinkTitle: "Tarayıcınızda Lark’a yetki verin",
        openAuthLinkDescription:
          "Yetkilendirmek için aşağıdaki bağlantıyı açın. DeerFlow otomatik kontrolü sürdürür ve onaydan sonra bağlantıyı kaydeder.",
        waitingAuthTitle: "Lark yetkilendirmesi bekleniyor",
        waitingAuthDescription:
          "Yeni açılan tarayıcı sayfasında yetkilendirmeyi tamamlayın. DeerFlow bu paneli otomatik günceller. Aşağıdaki düğmeyi yalnızca güncelleme olmazsa kullanın.",
        openAuthLink: "Bağlantıyı aç",
        copyAuthLink: "Bağlantıyı kopyala",
        completeAuth: "Yetkilendirmeyi tamamladım",
        continueAuth: "Tarayıcı onayını tamamladım, devam et",
        preparingAuthorization: "Yetkilendirme hazırlanıyor…",
        completingAuth: "Kontrol ediliyor…",
        authExpiresIn: (seconds) =>
          `Bu bağlantının süresi yaklaşık ${seconds} saniye sonra dolacak.`,
        installingTitle: "Resmî beceri paketi kuruluyor",
        installingDescription:
          "İşlem genellikle 30 saniye içinde biter. Yavaş ağlarda yaklaşık 1 dakika sürebilir. Kurulum tamamlandığında durum otomatik yenilenir.",
        installNextTitle: "Önce resmî beceri paketini kurun",
        installNextDescription:
          "Kurulumdan sonra /lark-doc, /lark-im, /lark-sheets ve ilgili beceriler beceri dizininde görünür.",
        cliNextTitle: "Gateway CLI’ı kur",
        cliNextDescription:
          "Beceri paketi kurulu ancak ağ geçidi lark-cli aracını bulamıyor. Yönetici yeniden kurduğunda yönetilen Gateway CLI indirilmeye çalışılır. Çevrim dışı kurulumlarda @larksuite/cli içeren bir imaj kullanılabilir.",
        configuredTitle: "Lark kimlik bilgileri yerel olarak yapılandırıldı",
        configuredDescription:
          "Kimlik bilgileri mevcut ancak geçerlilikleri Lark üzerinden kontrol edilmedi. Yetkiyi yenilemek ve doğrulamak için tekrar bağlanın.",
        connectedTitle: "Lark yetkisi hizmet üzerinden doğrulandı",
        connectedDescription:
          "Bu bağlantı sırasında mevcut kullanıcının yetkisi Lark üzerinden doğrulandı. Yetkiyi yenilemek veya izin eklemek için yeniden bağlanın.",
        authNextTitle: "Şimdi tarayıcıda yetkilendirmeyi tamamlayın",
        authNextDescription:
          "“Lark’ı bağla”ya tıklayın. DeerFlow önce durumu kontrol eder ve yalnızca bağlantı yoksa veya süresi dolduysa tarayıcıda yetkilendirme sayfasını açar.",
      },
    },
    skills: {
      diagnosticsTitle: "Yüklenemedi",
      diagnosticsScope:
        "Yalnızca kendi özel becerilerinizdeki YAML söz dizimi hataları gösterilir. SKILL.md dosyasını düzelttikten sonra becerileri yeniden yükleyin. Eksik üst bilgiler, üst veri doğrulama hataları, okunamayan veya UTF-8 olmayan dosyalar bildirilmez. Paylaşılan ve dışarıdan bağlanan paketler kapsam dışıdır.",
      diagnosticsInvalid: "Geçersiz YAML üst bilgisi.",
      diagnosticsQuote:
        "İki nokta üst üste ve ardından boşluk içeren değerleri tırnak içine alın.",
      diagnosticsRefresh: "Becerileri yeniden yükle",
      diagnosticsRefreshing: "Beceriler yeniden yükleniyor…",
      diagnosticsFailed:
        "Özel becerilerde YAML hataları kontrol edilemedi. Tekrar denemek için yeniden yükleyin.",
      diagnosticsReloadFailed: "Beceriler yeniden yüklenemedi. Tekrar deneyin.",
      exportPrevious: "Önceki 50 dosya",
      exportNotices: {
        skill_export_yaml_alias:
          "YAML takma adları dışa aktarılamaz. SKILL.md içinde takma adları açık değerlerle değiştirin.",
        skill_export_yaml_complexity:
          "YAML bildirimleri dışa aktarılamayacak kadar iç içe veya karmaşık.",
        skill_export_invalid_declaration:
          "Hatalı bir kimlik bilgisi bildirimi atlandı. SKILL.md dosyasını inceleyin.",
        skill_export_link: "Bağlantılı dosya veya dizinler dışa aktarılamaz.",
        skill_export_unsupported_node:
          "Yalnızca normal dosya ve dizinler desteklenir. Sabit bağlantılar ve özel dosyalar dışa aktarılamaz.",
        skill_export_invalid_path:
          "Bu yol taşınabilir değil veya başka bir yolla çakışıyor.",
        skill_export_nested_skill:
          "Kurulum aracı iç içe SKILL.md dosyalarını kabul etmez.",
        skill_export_executable_binary:
          "Kurulum aracı çalıştırılabilir ikili dosyaları kabul etmez.",
        skill_export_invalid_frontmatter:
          "SKILL.md geçerli bildirimler içermeli ve beceri adı klasör adıyla eşleşmelidir.",
        skill_export_sensitive_filename:
          "Dosya adından hareketle bu dosya yerel kimlik bilgileri veya depo üst verileri içerebilir.",
        skill_export_platform_declarations:
          "Bildirilen araçları ve kimlik bilgilerini hedef ortamda yapılandırın.",
      },
      exportSkill: "Dışa aktar",
      exportTitle: "Beceriyi dışa aktar",
      exportDescription: "Kayıtlı beceriyi .skill dosyası olarak indirin.",
      exportLoading: "Dosya listesi hazırlanıyor…",
      exportFiles: "Dosyalar",
      exportDirectories: "Dizinler",
      exportSize: "Sıkıştırılmamış boyut",
      exportContents: "Paket içeriği",
      exportMore: "Sonraki 50 dosya",
      exportRequirements: "Bildirilen gereksinimler",
      exportCompatibility: "Uyumluluk",
      exportTools: "İzin verilen araçlar",
      exportSecrets: "Kimlik bilgisi adları",
      exportOptional: "isteğe bağlı",
      exportRequired: "zorunlu",
      exportUndeclared: "Belirtilmedi",
      exportNone: "Yok",
      exportScope:
        "Becerinin içindeki tüm dosyalar dahildir. Beceri klasörü dışındaki hesap ayarları, konuşmalar ve geçmiş dahil değildir. Hedef ortamda araçları ve kimlik bilgilerini yeniden yapılandırın.",
      exportWarnings: "Paket içeriğini kontrol edin",
      exportWarningDescription:
        "Bu uyarılar dosya adlarına ve bildirimlere dayanır. Paket dosyalarına yazılan gizli bilgiler olduğu gibi dahil edilir. Güvenlik taraması yapılmaz.",
      exportBlocked: "Bu paket dışa aktarılamaz",
      exportDownload: ".skill dosyasını indir",
      exportDownloading: "İndirme hazırlanıyor…",
      exportHandedOff: "Dosya indirilmek üzere tarayıcınıza iletildi.",
      exportChanged:
        "Beceri değişti. İndirmeden önce dosya listesini yenileyin.",
      exportRefresh: "Dosya listesini yenile",
      exportFailed: "Beceri dışa aktarılamadı. Tekrar deneyin.",
      exportBusy:
        "İki dışa aktarma işlemi sürüyor. Biraz sonra tekrar deneyin.",
      exportTimeout:
        "Paket hazırlığı zaman aşımına uğradı. Biraz sonra tekrar deneyin.",
      exportLimit: "Paket dışa aktarma sınırını aşıyor.",
      exportNotFound:
        "Bu özel beceri artık mevcut değil. Beceri listesini yenileyin.",
      createSkill: "Beceri oluştur",
      emptyTitle: "Henüz ajan becerisi yok",
      emptyDescription:
        "Ajan becerisi klasörlerini DeerFlow kök dizinindeki `/skills/custom` klasörüne yerleştirin.",
      emptyButton: "İlk becerinizi oluşturun",
      adminRequired:
        "Ajan becerilerini yönetmek için yönetici yetkisi gerekir.",
      installAdminRequired:
        "Ajan becerilerini kurmak için yönetici yetkisi gerekir.",
      installFromFile: ".skill dosyasını kur",
      installingArchive: "Kuruluyor…",
      invalidArchive: ".skill uzantılı bir dosya seçin.",
      archiveTooLarge: "Beceri arşivi en fazla 100 MiB olabilir.",
      installFailed: "Beceri arşivi kurulamadı.",
    },
    notification: {
      title: "Bildirim",
      description:
        "DeerFlow yalnızca pencere etkin değilken tamamlanma bildirimi gönderir. Böylece uzun süren görevlerde başka işlere geçebilir ve görev bittiğinde bildirim alabilirsiniz.",
      requestPermission: "Bildirim izni iste",
      deniedHint:
        "Bildirim izni reddedildi. Tamamlanma uyarılarını almak için tarayıcınızın site ayarlarından izin verebilirsiniz.",
      testButton: "Test bildirimi gönder",
      testTitle: "DeerFlow",
      testBody: "Bu bir test bildirimidir.",
      notSupported: "Tarayıcınız bildirimleri desteklemiyor.",
      disableNotification: "Bildirimleri kapat",
      channels: {
        title: "Zamanlanmış görev bildirimleri",
        description:
          "Zamanlanmış görev güncellemelerini alacak bağlı uygulamaları seçin. Bildirimleri kapatmak sohbeti etkilemez. Bekleyen bildirimler ve tekrar denemeleri iptal edilir. Yeniden açtığınızda eski güncellemeler gönderilmez. Gönderimi başlamış bildirimler yine de ulaşabilir.",
        providers: {
          feishu: "Feishu / Lark",
          wecom: "WeCom",
          wechat: "WeChat",
          qq: "QQ",
        },
        toggleLabel: (provider: string) =>
          `${provider} zamanlanmış görev bildirimleri`,
        eventsTitle: "Görev ve hedef bildirimleri",
        eventsDescription:
          "Web’de veya arka planda çalışan normal görevler ve hedefler için yukarıda etkinleştirdiğiniz uygulamalara isteğe bağlı hatırlatıcılar gönderilir (varsayılan olarak kapalı).",
        events: {
          run_completed: "Görev veya hedef tamamlandı",
          run_failed: "Görev veya hedef başarısız oldu",
          human_input_requested: "Girdiniz gerekiyor",
        },
        eventToggleLabel: (event: string) => `${event} bildirimleri`,
        loading: "Bildirim tercihleri yükleniyor…",
        saving: "Kaydediliyor…",
        loadFailed: "Bildirim tercihleri yüklenemedi. Tekrar deneyin.",
        saveFailed:
          "Değişiklik kaydedilemedi. Önceki ayar gösteriliyor. Tekrar deneyin.",
        unavailable: "Bu hizmet henüz bildirim tercihlerini desteklemiyor.",
        empty:
          "Ayarlar → Kanallar bölümünden zamanlanmış görev bildirimlerini destekleyen bir uygulama bağlayın.",
        retry: "Tekrar dene",
      },
    },
    account: {
      profileTitle: "Profil",
      email: "E-posta",
      role: "Rol",
      ssoProvider: "SSO",
      changePasswordTitle: "Parolayı değiştir",
      changePasswordDescription: "Hesap parolanızı güncelleyin.",
      ssoPasswordDescription: "Parolanızı SSO sağlayıcınız yönetiyor.",
      ssoPasswordMessage:
        "Bu hesapta {provider} ile oturum açıldığı için DeerFlow parolayı buradan yönetemez veya değiştiremez. SSO sağlayıcınızın hesap ayarlarını kullanın.",
      currentPassword: "Mevcut parola",
      newPassword: "Yeni parola",
      confirmNewPassword: "Yeni parolayı doğrulayın",
      passwordMismatch: "Yeni parolalar eşleşmiyor",
      passwordTooShort: "Parola en az 8 karakter olmalıdır",
      passwordChangedSuccess: "Parola değiştirildi",
      networkError: "Ağ hatası. Tekrar deneyin.",
      updating: "Güncelleniyor…",
      updatePassword: "Parolayı güncelle",
      signOut: "Oturumu kapat",
    },
    acknowledge: {
      emptyTitle: "Teşekkürler",
      emptyDescription: "Katkıda bulunanlar ve teşekkürler burada görünecek.",
    },
  },
  login: {
    signInTitle: "Hesabınızda oturum açın",
    createAccountTitle: "Yeni hesap oluşturun",
    email: "E-posta",
    emailPlaceholder: "siz@example.com",
    password: "Parola",
    passwordPlaceholder: "•••••••",
    rememberMe: "Oturumumu açık tut",
    rememberMeDescription:
      "Mümkün olduğunda bu tarayıcı oturumunu açık tutun. DeerFlow yalnızca e-posta adresinizi saklar, parolanızı asla saklamaz.",
    pleaseWait: "Lütfen bekleyin…",
    signIn: "Oturum aç",
    createAccount: "Hesap oluştur",
    createAdminAccount: "Yönetici hesabı oluştur",
    adminSetupRequiredTitle: "Yönetici kurulumu gerekli",
    adminSetupRequiredDescription:
      "Yeni kullanıcı hesapları oluşturulmadan önce bir DeerFlow yönetici hesabı gerekir.",
    orContinueWith: "Veya şununla devam edin",
    ssoHint:
      "Hesabınız tek oturum açma kullanıyorsa aşağıdaki seçenekle giriş yapın.",
    continueWith: (provider: string) => `${provider} ile devam et`,
    noAccountSignUp: "Hesabınız yok mu? Kaydolun",
    haveAccountSignIn: "Zaten hesabınız var mı? Oturum açın",
    backToHome: "← Ana sayfaya dön",
    networkError: "Ağ hatası. Tekrar deneyin.",
    serviceUnavailableTitle: "Hizmet geçici olarak kullanılamıyor",
    serviceUnavailableDescription:
      "Ağ geçidi çok geç yanıt veriyor. Çalıştığını kontrol edip tekrar deneyin.",
    retry: "Tekrar dene",
    authFailed: "Kimlik doğrulanamadı.",
    errors: {
      sso_failed:
        "SSO ile giriş başarısız oldu. Tekrar deneyin veya e-postayla giriş yapın.",
      sso_cancelled: "SSO ile giriş iptal edildi.",
      sso_account_exists:
        "Bu e-posta adresiyle bir hesap zaten var. Parolanızla oturum açın veya yöneticinize başvurun.",
      sso_not_allowed:
        "Hesabınızın SSO ile giriş yapmasına izin verilmiyor. Yöneticinize başvurun.",
      account_disabled: "Bu hesap devre dışı bırakıldı. Yöneticinize başvurun.",
      invalid_email: "Geçerli bir e-posta adresi girin.",
      password_too_short: "Parola en az 6 karakter olmalıdır.",
      registration_password_too_short: "Parola en az 8 karakter olmalıdır.",
    },
  },
};
