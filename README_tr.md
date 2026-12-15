# 🦌 DeerFlow - 2.0

[English](README.md) | [中文](README_zh.md) | [日本語](README_ja.md) | [Français](README_fr.md) | [Русский](README_ru.md) | [Português](README_pt.md) | [한국어](README_ko.md) | Türkçe

[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](backend/pyproject.toml)
[![Node.js](https://img.shields.io/badge/Node.js-22%2B-339933?logo=node.js&logoColor=white)](Makefile)
[![Lisans: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

<a href="https://trendshift.io/repositories/14699" target="_blank"><img src="https://trendshift.io/api/badge/repositories/14699" alt="bytedance%2Fdeer-flow | Trendshift" style="width: 250px; height: 55px;" width="250" height="55"/></a>
> DeerFlow, 2. sürümün yayımlanmasının ardından 28 Şubat 2026’da GitHub Trending’de 🏆 birinci oldu. Bunu mümkün kılan topluluğumuza sonsuz teşekkürler! 💪🔥

DeerFlow (**D**eep **E**xploration and **E**fficient **R**esearch **Flow**), yapay zekâ ajanları için açık kaynaklı, kapsamlı bir **çalışma ortamıdır**. **Alt ajanları**, **belleği** ve **yalıtılmış ortamları** birlikte yönetir. **Genişletilebilir beceriler** sayesinde çok çeşitli görevleri yerine getirebilir.

https://github.com/user-attachments/assets/a8bcadc4-e040-4cf2-8fda-dd768b999c18

> [!NOTE]
> **DeerFlow 2.0 sıfırdan yazıldı.** İlk sürümle ortak kodu yoktur. İlk Deep Research çatısını arıyorsanız bakım çalışmaları [`1.x` dalında](https://github.com/bytedance/deer-flow/tree/main-1.x) sürüyor. Bu dala da katkıda bulunabilirsiniz. Yeni özellikler artık 2.0 için geliştiriliyor.

## Resmî web sitesi

[**Resmî web sitemizde**](https://deerflow.tech) daha fazla bilgi edinebilir ve **gerçek kullanım örneklerini** inceleyebilirsiniz.
Ana sayfada herkese açık olarak işaretlenen örnekleri oturum açmadan salt okunur modda görüntüleyebilirsiniz.

## Kardeş projeler

<img width="446" height="280" alt="LLM Space" align="middle" src="https://github.com/user-attachments/assets/077edef4-d560-41af-bb0d-d0a5f14fcc20" />

- [**LLM Space**](https://github.com/deer-flow/llm-space) ile tanışın. DeerFlow’u geliştirirken kullandığımız bu masaüstü uygulamasında ajan fikirlerinizi prototipe dönüştürebilir, çalışma ortamındaki her adımı inceleyebilir, hatayla sonuçlanan adımları yeniden çalıştırabilir ve performansı karşılaştırabilirsiniz.

## BytePlus Agent Plan

- Tek bir anahtarla büyük dil modellerine (LLM) erişin, Seedream ile görsel ve slayt, Seedance 2.5 ile video üretin.
- [BytePlus Agent Plan](https://www.byteplus.com/en/activity/agentplan?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow)
- [Çin ana karasından erişim için buraya tıklayın](https://www.volcengine.com/activity/codingplan?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow)

## InfoQuest

BytePlus’ın geliştirdiği akıllı web arama ve tarama araçları artık DeerFlow ile entegre çalışıyor. [InfoQuest’i çevrim içi ücretsiz deneyebilirsiniz.](https://docs.byteplus.com/en/docs/InfoQuest/What_is_Info_Quest)

<a href="https://docs.byteplus.com/en/docs/InfoQuest/What_is_Info_Quest" target="_blank">
  <img
    src="https://sf16-sg.tiktokcdn.com/obj/eden-sg/hubseh7bsbps/20251208-160108.png"   alt="InfoQuest_banner"
  />
</a>

---

## Tek cümleyle ajana kurulum yaptırma

Claude Code, Codex, Cursor, Windsurf veya başka bir kodlama ajanı kullanıyorsanız kurulum için şu komutu verebilirsiniz.

```text
Gerekirse DeerFlow deposunu klonla, ardından https://raw.githubusercontent.com/bytedance/deer-flow/main/Install.md adresindeki yönergeleri izleyerek yerel geliştirme ortamını hazırla.
```

Bu isteği alan kodlama ajanı gerekirse depoyu klonlar ve varsa Docker’ı tercih eder. Sizin tamamlamanız gereken ayarları ve sırada çalıştıracağınız komutu tam olarak belirtip durur.

## Hızlı başlangıç

```bash
git clone https://github.com/bytedance/deer-flow.git
cd deer-flow
make setup          # Etkileşimli sihirbaz config.yaml ve .env dosyalarını oluşturur (yaklaşık 2 dakika)
```

Ardından DeerFlow’u Docker ile (önerilen yöntem) veya doğrudan bilgisayarınızda çalıştırın.

```bash
# Docker
make docker-init    # Yalıtılmış ortam imajını indirir (ilk kurulumda ve imaj güncellendiğinde)
make docker-start   # Servisleri başlatır
```

```bash
# Yerel geliştirme
make check          # Node.js 22+, pnpm, uv ve nginx kurulumlarını denetler
make install
make dev
```

Yerel komutlar, `frontend/package.json` dosyasında sabitlenen pnpm sürümünü kullanır. `PATH` üzerinde sistem genelinde yüklü farklı bir pnpm sürümü bulunursa komutlar Corepack yüklüyse onu kullanır. Corepack yoksa ön yüz bağımlılıklarını yüklemeden önce sürüm uyuşmazlığını bildirir.

Model için kimlik bilgilerini ayarladıktan sonra `make doctor` komutunu çalıştırın. Bu komut, yer tutucu olduğu açıkça anlaşılan API anahtarlarını eksik yapılandırma olarak bildirir. Model çağrılarını denemeden önce bunları gerçek anahtarlarla değiştirin.

Tarayıcınızda http://localhost:2026 adresini açın.

- Tüm ayarlar, sağlayıcılar ve elle kurulum için [Yapılandırma](docs/guide/configuration.md) kılavuzuna bakın.
- Docker ayrıntıları, kaynak gereksinimleri, yükseltmeler, başlatma modları ve üretim ortamına dağıtım için [Uygulamayı çalıştırma](docs/guide/deployment.md) kılavuzuna bakın.
- Redis’te denetim noktası önbelleği için özel bir ön ek kullanıyorsanız [Redis denetim noktası geçmişi önbelleğini yükseltme](docs/guide/deployment.md#redis-checkpoint-history-cache-upgrade) bölümünü inceleyin.
- Uygulamayı bir sunucuda çalıştırmadan veya localhost dışından erişime açmadan önce [Güvenlik uyarısını](docs/guide/security.md) okuyun.

## Derin araştırmadan kapsamlı bir ajan çalışma ortamına

DeerFlow yola bir derin araştırma çatısı olarak çıktı. Topluluğumuz projeyi hızla benimsedi. Geliştiriciler daha ilk günden veri işleme hatları kurmak, sunum hazırlamak, gösterge panelleri oluşturmak ve içerik iş akışlarını otomatikleştirmek gibi hiç öngörmediğimiz işler için DeerFlow’u kullanmaya başladı.

Böylece DeerFlow’un araştırmanın ötesinde bir işlev gördüğünü fark ettik. Ajanlara işlerini yapabilmeleri için gereken altyapıyı sunan bir **çalışma ortamı** (harness) geliştirmiştik.

Bu yüzden DeerFlow’u sıfırdan yeniden inşa ettik.

DeerFlow 2.0, tüm bileşenleri kullanıma hazır ve bütünüyle genişletilebilir bir ajan çalışma ortamı sunar. LangGraph ve LangChain üzerine kurulu bu ortamda dosya sistemi, bellek, beceriler ve yalıtılmış ortamda komut çalıştırma desteği bulunur. Ajanlar karmaşık, çok adımlı görevleri planlayabilir ve bu görevler için alt ajanlar başlatabilir.

DeerFlow’u olduğu gibi kullanabilir veya bileşenlerini ihtiyaçlarınıza göre uyarlayabilirsiniz.

## Kılavuzlar

Her kılavuz kendi konusunu ayrıntılı olarak ele alır.

| Konu | Kılavuz |
| --- | --- |
| Modeller, sağlayıcılar, `config.yaml`, ortam değişkenleri | [Yapılandırma](docs/guide/configuration.md) |
| DeepSeek ile web araması, düşünme modu ve kaynaklardan alıntılar | [DeepSeek ile web araması](backend/docs/CONFIGURATION.md#deepseek-web-search) |
| DDG web aramasında kaynak filtreleri | [DuckDuckGo kaynak filtreleri](backend/docs/CONFIGURATION.md#duckduckgo-source-filters) |
| Docker, yerel geliştirme, yükseltmeler, üretim ortamına dağıtım | [Uygulamayı çalıştırma](docs/guide/deployment.md) |
| Çalışma alanındaki dosya araçları, yalıtılmış kabuk sağlayıcıları, yüklemeler ve çıktılar | [Yalıtılmış ortam (sandbox)](docs/guide/sandbox.md) |
| boxd makineleri, çıktı kopyalama sınırları ve temizleme işlemini yeniden deneme | [boxd yalıtılmış ortam sağlayıcısı](backend/packages/harness/deerflow/community/boxd_sandbox/README.md) |
| BytePlus veFaaS ile bulutta yalıtılmış ortamlar, SigV4 kontrol düzlemi ve isteğe bağlı TOS bağlama noktaları | [veFaaS yalıtılmış ortam sağlayıcısı](backend/packages/harness/deerflow/community/vefaas_sandbox/README.md) |
| Beceriler, yerleşik araçlar, betik tabanlı iş akışları, Claude Code entegrasyonu | [Beceriler ve araçlar](docs/guide/skills-and-tools.md) |
| MCP sunucuları ve modele özgü görsel işleme | [MCP sunucusu](docs/guide/mcp.md), [Görsel sonuçlar](backend/docs/MCP_SERVER.md#image-results-and-model-capabilities) |
| Alt ajanlar, görev devri ve isteğe bağlı SQLite denetim noktası geçmişi | [Alt ajanlar](docs/guide/subagents.md), [Bir konuşmanın alt ajan geçmişini inceleme](docs/guide/subagents.md#inspect-one-threads-child-history), [Araç kısıtlamaları](docs/guide/subagents.md#tool-restrictions) |
| Yayımlanan eklentiler ve kurulum | [Eklenti dizini](examples/README.md#published-extensions) |
| Ajan ekipleri, SQLite/PostgreSQL ile kalıcı depolama ve kapanış davranışı | [Ajan ekipleri eklentisi](https://github.com/deer-flow/deerflow-extension-agent-teams#readme) |
| Uzun süreli bellek | [Uzun süreli bellek](docs/guide/memory.md) |
| OpenViking bellek altyapısı ve OpenViking SuperAgent çalışma ortamı | [OpenViking entegrasyonu](docs/OPENVIKING.md) |
| Oturum hedefleri, bağlam sıkıştırma, yapılacak iş sayaçları, görev notları, kanıta dayalı kararlar | [Bağlam, hedefler ve ajan kararları](docs/guide/context.md) |
| Özel bilgi kaynaklarında arama (RAGFlow) | [Özel bilgi kaynaklarından veri alma](docs/guide/knowledge-retrieval.md) |
| Ajanla tarayıcı denetimi | [Ajanla tarayıcı denetimi](docs/guide/browser-control.md) |
| Projeler, talimatlar, belge rafı | [Projeler](docs/guide/projects.md) |
| Zamanlanmış görevler | [Zamanlanmış görevler](docs/guide/scheduled-tasks.md) |
| Feishu, Slack, Telegram, Discord, DingTalk ve diğer anlık mesajlaşma kanalları | [Anlık mesajlaşma kanalları](docs/guide/im-channels.md) |
| GitHub webhook’ları ve araç kurulumu | [GitHub olaylarıyla tetiklenen ajanlar](backend/docs/GITHUB_AGENTS.md) |
| Dosya ekleri, indirmeler ve Office dosyalarının önizlemeleri | [Dosya önizlemeleri](docs/guide/file-previews.md) |
| Token kullanım paneli, çalışma alanı, sohbet arşivi | [Çalışma alanı arayüzü](docs/guide/workspace.md) |
| Terminalde çalışma ortamı | [Terminal arayüzü (TUI)](docs/guide/tui.md) |
| Kişisel erişim belirteçleri, akış işlemleri, gömülü Python istemcisi | [API erişimi ve Python istemcisi](docs/guide/api-and-client.md) |
| İz kayıtlarını ilişkilendirme, LangSmith, Langfuse, Monocle | [İzleme ve gözlemlenebilirlik](docs/guide/observability.md) |
| Dağıtım riskleri, yönetici yetkileri, güvenlik önerileri | [Güvenlik uyarısı](docs/guide/security.md) |

## Önerilen modeller

DeerFlow, OpenAI uyumlu bir API sunan tüm büyük dil modelleriyle çalışır. En iyi sonuçları şu özellikleri destekleyen modellerle alırsınız.

- Derin araştırma ve çok adımlı görevler için **geniş bağlam penceresi** (100 bin veya daha fazla token)
- Planları koşullara göre uyarlamak ve karmaşık görevleri parçalara ayırmak için **akıl yürütme**
- Görselleri ve videoları anlamak için **çok modlu girdi desteği**
- İşlevleri güvenilir biçimde çağırmak ve yapılandırılmış çıktılar üretmek için **güçlü araç kullanma becerisi**

## Diğer belgeler

- [Install.md](Install.md) – Kodlama ajanları için kurulum talimatları
- [Yapılandırma başvuru kılavuzu](backend/docs/CONFIGURATION.md) – Tüm `config.yaml` seçenekleri
- [Arka uç mimarisi](backend/README.md) – Arka uç mimarisi ve API başvuru kılavuzu
- [Konuşma paylaşımı](docs/guide/sharing.md) – Süresi dolan anlık görüntüler, dosya bağlantıları ve önizlemeleri, çalışma alanı kopyaları
- [Mimariye genel bakış](docs/ARCHITECTURE.md) – Servislerin birlikte nasıl çalıştığı
- [Katkı kılavuzu](CONTRIBUTING.md) – Geliştirme ortamı, iş akışı ve testler
- [Değişiklik günlüğü](CHANGELOG.md) – Sürüm notları

## ⚠️ Güvenlik uyarısı

DeerFlow komut çalıştırabilir, dosyaları okuyabilir ve dosyalara yazabilir. Güvenilir bir yerel ortamda çalışacak şekilde tasarlanmıştır. Gateway yönetici hesabına sahip olmak, ana makinede kod çalıştırma yetkisine sahip olmakla eşdeğerdir. DeerFlow’u bir sunucuya kurmadan veya ağ üzerinden erişime açmadan önce [Güvenlik uyarısının](docs/guide/security.md) tamamını ve [SECURITY.md](SECURITY.md) dosyasını okuyun.

Çalışma sırasında araç kullanımı için onay isteme özelliği varsayılan olarak kapalıdır. Bu özellik kapalıysa Gateway başlatılırken uyarı verir. Özelliği yapılandırmak için [Beceriler ve araçlar](docs/guide/skills-and-tools.md) kılavuzuna bakın.

## Katkıda bulunma

Katkılarınızı bekliyoruz! Geliştirme ortamının kurulumu, iş akışı ve katkı kuralları için [CONTRIBUTING.md](CONTRIBUTING.md) dosyasını inceleyin.

## Lisans

Bu açık kaynaklı proje [MIT Lisansı](LICENSE) kapsamında sunulmaktadır.

## Teşekkürler

DeerFlow, açık kaynak topluluğunun emeğiyle hayat buldu. DeerFlow’u mümkün kılan tüm açık kaynak projelerine ve katkıda bulunan herkese minnettarız.

LangChain ve LangGraph ekiplerine ayrıca teşekkür ederiz.

- **[LangChain](https://github.com/langchain-ai/langchain)** sayesinde büyük dil modelleriyle etkileşim kuruyor ve işlem zincirlerini kolayca birbirine bağlıyoruz.
- **[LangGraph](https://github.com/langchain-ai/langgraph)** birden çok ajanın birlikte çalışmasını sağlayarak DeerFlow’un karmaşık iş akışlarını mümkün kılıyor.

Bu projeler açık kaynakta iş birliğinin neler başarabileceğini gösteriyor. Onların attığı temeller üzerinde çalışmaktan gurur duyuyoruz.

### Başlıca katkıda bulunanlar

Vizyonları, tutkuları ve emekleriyle `DeerFlow` projesine hayat veren çekirdek ekibimize gönülden teşekkür ederiz.

- **[Daniel Walnut](https://github.com/hetaoBackend/)**
- **[Henry Li](https://github.com/magiccube/)**

Kararlılığınız ve uzmanlığınız DeerFlow’un başarısında belirleyici oldu. Bu yolculuğa öncülük etmenizden onur duyuyoruz.

## Yıldız geçmişi

[![Yıldız geçmişi grafiği](https://star-history.dera.page/svg?repos=bytedance/deer-flow&type=Date)](https://star-history.dera.page/#bytedance/deer-flow&Date)
