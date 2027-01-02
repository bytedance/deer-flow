[English](README.md) | [中文](README_zh.md) | [日本語](README_ja.md) | [Français](README_fr.md) | [Русский](README_ru.md) | [Português](README_pt.md) | [한국어](README_ko.md) | العربية

[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](backend/pyproject.toml)
[![Node.js](https://img.shields.io/badge/Node.js-22%2B-339933?logo=node.js&logoColor=white)](Makefile)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

<a href="https://trendshift.io/repositories/14699" target="_blank"><img src="https://trendshift.io/api/badge/repositories/14699" alt="bytedance%2Fdeer-flow | Trendshift" style="width: 250px; height: 55px;" width="250" height="55"/></a>

<div dir="rtl">

> في 28 فبراير 2026، تصدّر DeerFlow قائمة GitHub Trending في المركز 🏆 الأول بعد إطلاق الإصدار 2. شكرًا جزيلًا لمجتمعنا الرائع — أنتم من صنع هذا الإنجاز! 💪🔥

&rlm;DeerFlow، اختصارًا لـ **D**eep **E**xploration and **E**fficient **R**esearch **Flow** (الاستكشاف العميق وسير البحث الفعّال)، هو **إطار تشغيل الوكلاء الخارق (super agent harness)** مفتوح المصدر ينسّق عمل **الوكلاء الفرعيين (sub-agents)** و**الذاكرة (memory)** و**بيئات التشغيل المعزولة (sandboxes)** لإنجاز أي مهمة تقريبًا، بالاعتماد على **مهارات (skills)** قابلة للتوسعة.

https://github.com/user-attachments/assets/a8bcadc4-e040-4cf2-8fda-dd768b999c18

</div>

> [!NOTE]
> &rlm;**DeerFlow 2.0 إعادة كتابة كاملة من الصفر.** لا يتشارك أي كود مع الإصدار الأول. إذا كنت تبحث عن إطار عمل البحث العميق الأصلي (Deep Research)، فستجده في [الفرع <span dir="ltr">`1.x`</span>](https://github.com/bytedance/deer-flow/tree/main-1.x)، وصيانته مستمرة — والمساهمات هناك ما زالت مرحَّبًا بها. أما التطوير النشط فقد انتقل إلى الإصدار 2.0.

<div dir="rtl">

## الموقع الرسمي

اطّلع على المزيد وشاهد **عروضًا حقيقية** في [**موقعنا الرسمي**](https://deerflow.tech).
تُفتح دراسات الحالة في الصفحة الرئيسية بوصفها عروضًا للقراءة فقط ضمن قائمة مسموح بها، دون الحاجة إلى تسجيل الدخول.

## المشاريع الشقيقة

<img width="446" height="280" alt="image" align="middle" src="https://github.com/user-attachments/assets/077edef4-d560-41af-bb0d-d0a5f14fcc20" />

- &rlm;[**LLM Space**](https://github.com/deer-flow/llm-space) - تعرّف على سلاحنا السري وراء DeerFlow — أداة سطح مكتب واحدة لبناء نماذج أولية لأفكار الوكلاء، وفحص كل خطوة من خطوات إطار التشغيل، وإعادة تشغيل حالات الفشل، وقياس الأداء.

## BytePlus Agent Plan

- مفتاح واحد لنماذج اللغة الكبيرة (LLMs) وصور وشرائح Seedream وفيديو Seedance 2.5
- [BytePlus Agent Plan](https://www.byteplus.com/en/activity/agentplan?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow)
- [中国大陆地区请点击这里](https://www.volcengine.com/activity/codingplan?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow)

## InfoQuest

أضاف DeerFlow حديثًا مجموعة أدوات البحث والزحف الذكية التي طوّرتها BytePlus بشكل مستقل — [InfoQuest (يدعم التجربة المجانية عبر الإنترنت)](https://docs.byteplus.com/en/docs/InfoQuest/What_is_Info_Quest)

<a href="https://docs.byteplus.com/en/docs/InfoQuest/What_is_Info_Quest" target="_blank">
  <img
    src="https://sf16-sg.tiktokcdn.com/obj/eden-sg/hubseh7bsbps/20251208-160108.png"   alt="InfoQuest_banner"
  />
</a>

---

## إعداد الوكيل بسطر واحد

إذا كنت تستخدم Claude Code أو Codex أو Cursor أو Windsurf أو أي وكيل برمجة آخر، فيمكنك تزويده بتعليمات الإعداد في جملة واحدة:

</div>

```text
Help me clone DeerFlow if needed, then bootstrap it for local development by following https://raw.githubusercontent.com/bytedance/deer-flow/main/Install.md
```

<div dir="rtl">

هذا الموجّه (prompt) مخصص لوكلاء البرمجة. فهو يطلب من الوكيل استنساخ المستودع (repository) عند الحاجة، واختيار Docker إن كان متاحًا، ثم التوقف مع عرض الأمر التالي بدقة وأي إعدادات ناقصة ما زال على المستخدم توفيرها.

## البدء السريع

</div>

```bash
git clone https://github.com/bytedance/deer-flow.git
cd deer-flow
make setup          # interactive wizard: writes config.yaml and .env (about 2 minutes)
```

<div dir="rtl">

ثم شغّل DeerFlow باستخدام Docker (موصى به) أو شغّله محليًا:

</div>

```bash
# Docker
make docker-init    # pull the sandbox image (once, or when the image updates)
make docker-start   # start services
```

```bash
# Local development
make check          # verifies Node.js 22+, pnpm, uv, nginx
make install
make dev
```

<div dir="rtl">

تستخدم الأوامر المحلية إصدار pnpm المحدد في `frontend/package.json`. وإذا كان
على `PATH` إصدار عام مختلف من pnpm، فإنها تستخدم Corepack عند توفره؛ وإلا
فإنها تُبلغ عن عدم تطابق الإصدار قبل تثبيت اعتماديات (dependencies) الواجهة الأمامية.

شغّل `make doctor` بعد إعداد بيانات اعتماد (credentials) النموذج. فهو يُبلغ عن مفاتيح API الوهمية الواضحة (placeholder) على أنها تهيئة غير مكتملة؛ استبدلها بمفاتيح حقيقية قبل اختبار استدعاءات النموذج.

افتح http://localhost:2026.

- جميع خيارات التهيئة والمزوّدين والإعداد اليدوي: [التهيئة](docs/guide/configuration.md)
- تفاصيل Docker والأحجام والترقيات وأوضاع بدء التشغيل والنشر في بيئة الإنتاج: [تشغيل التطبيق](docs/guide/deployment.md)
- ترقية البادئة المخصّصة (custom prefix) لذاكرة التخزين المؤقت لسجل نقاط التحقق (checkpoints) في Redis: [ترقية ذاكرة التخزين المؤقت لسجل نقاط التحقق في Redis](docs/guide/deployment.md#redis-checkpoint-history-cache-upgrade)
- التشغيل على خادم أو إتاحته خارج localhost: اقرأ [إشعار الأمان](docs/guide/security.md) أولًا

## من البحث العميق إلى إطار تشغيل الوكلاء الخارق

بدأ DeerFlow إطارَ عمل للبحث العميق (Deep Research)، وانطلق به المجتمع إلى آفاق أبعد. فمنذ إطلاقه، تجاوز المطورون به حدود البحث: بنوا خطوط معالجة البيانات (pipelines)، وولّدوا عروض الشرائح، وأنشأوا لوحات التحكم، وأتمتوا سير عمل المحتوى. أمور لم نتوقعها قط.

أخبرنا ذلك بشيء مهم: لم يكن DeerFlow مجرد أداة بحث. بل كان **إطار تشغيل** — بيئة تشغيل تمنح الوكلاء البنية التحتية اللازمة لإنجاز العمل فعلًا.

لذلك أعدنا بناءه من الصفر.

لم يعد DeerFlow 2.0 إطار عمل تجمّع أجزاءه بنفسك. إنه إطار تشغيل وكلاء خارق، متكامل العُدّة وقابل للتوسعة بالكامل. بُني على LangGraph و LangChain، ويأتي جاهزًا للاستخدام بكل ما يحتاجه الوكيل: نظام ملفات، وذاكرة، ومهارات، وتنفيذ يراعي بيئة التشغيل المعزولة، والقدرة على التخطيط وإنشاء وكلاء فرعيين للمهام المعقدة متعددة الخطوات.

استخدمه كما هو، أو فكّكه وصُغه على مقاسك.

## الأدلة

كل دليل هو المرجع الكامل لموضوعه. افتح الدليل الذي تحتاجه.

| الموضوع | الدليل |
| --- | --- |
| النماذج والمزوّدون و `config.yaml` ومتغيرات البيئة | [التهيئة](docs/guide/configuration.md) |
| بحث الويب في DeepSeek ووضع التفكير ومقتطفات الاستشهاد | [بحث الويب في DeepSeek](backend/docs/CONFIGURATION.md#deepseek-web-search) |
| مرشّحات المصادر (filters) في بحث الويب عبر DDG | [مرشّحات المصادر في DuckDuckGo](backend/docs/CONFIGURATION.md#duckduckgo-source-filters) |
| Docker والتطوير المحلي والترقيات والنشر في بيئة الإنتاج | [تشغيل التطبيق](docs/guide/deployment.md) |
| أدوات ملفات مساحة العمل ومزوّدو الصدفة (shell) المعزولة والرفع والمخرجات | [بيئة التشغيل المعزولة](docs/guide/sandbox.md) |
| أجهزة boxd ونسخ المخرجات المحدودة وإعادة محاولات التنظيف | [مزوّد بيئة التشغيل المعزولة boxd](backend/packages/harness/deerflow/community/boxd_sandbox/README.md) |
| بيئات تشغيل معزولة سحابية عبر BytePlus veFaaS ومستوى التحكم (control plane) SigV4 وربط وحدات تخزين TOS (mounts) الاختياري | [مزوّد بيئة التشغيل المعزولة veFaaS](backend/packages/harness/deerflow/community/vefaas_sandbox/README.md) |
| المهارات والأدوات المدمجة وسير العمل بالنصوص البرمجية والتكامل مع Claude Code | [المهارات والأدوات](docs/guide/skills-and-tools.md) |
| خوادم MCP ومعالجة الصور الخاصة بكل نموذج | [خادم MCP](docs/guide/mcp.md)، [نتائج الصور](backend/docs/MCP_SERVER.md#image-results-and-model-capabilities) |
| الوكلاء الفرعيون وتفويض المهام وسجل نقاط التحقق الاختياري في SQLite | [الوكلاء الفرعيون](docs/guide/subagents.md)، [فحص السجل الفرعي لسلسلة رسائل واحدة](docs/guide/subagents.md#inspect-one-threads-child-history)، [قيود الأدوات](docs/guide/subagents.md#tool-restrictions)، [استرداد الدُّفعات وتشخيص النتائج](backend/docs/BATCH_CONTINUATION.md#conservative-recovery-opt-in) |
| الإضافات المنشورة وتثبيتها | [فهرس الإضافات](examples/README.md#published-extensions) |
| فرق الوكلاء والتخزين الدائم في SQLite/PostgreSQL وسلوك الإيقاف | [إضافة فرق الوكلاء](https://github.com/deer-flow/deerflow-extension-agent-teams#readme) |
| الذاكرة طويلة المدى | [الذاكرة طويلة المدى](docs/guide/memory.md) |
| محرّك تخزين الذاكرة OpenViking (backend) وبيئة تشغيل OpenViking SuperAgent | [تكامل OpenViking](docs/OPENVIKING.md) |
| أهداف الجلسة وضغط السياق (compaction) وعدادات قائمة المهام (todo) وملاحظات المهام والقرارات المبنية على الأدلة | [السياق والأهداف وقرارات الوكيل](docs/guide/context.md) |
| استرجاع المعرفة الخاصة (RAGFlow) | [استرجاع المعرفة الخاصة](docs/guide/knowledge-retrieval.md) |
| التحكم الوكيلي في المتصفح | [التحكم الوكيلي في المتصفح](docs/guide/browser-control.md) |
| المشاريع والتعليمات ورفّ المستندات | [المشاريع](docs/guide/projects.md) |
| المهام المجدولة | [المهام المجدولة](docs/guide/scheduled-tasks.md) |
| قنوات المراسلة Feishu و Slack و Telegram و Discord و DingTalk وغيرها | [قنوات المراسلة](docs/guide/im-channels.md) |
| Webhooks في GitHub وإعداد الأدوات | [الوكلاء المعتمدون على أحداث GitHub](backend/docs/GITHUB_AGENTS.md) |
| مرفقات الملفات وتنزيلها ومعاينات Office | [معاينة الملفات](docs/guide/file-previews.md) |
| لوحة استهلاك الرموز (tokens) ومساحة العمل وأرشيف المحادثات | [واجهة مساحة العمل](docs/guide/workspace.md) |
| محطة العمل الطرفية | [محطة العمل الطرفية (TUI)](docs/guide/tui.md) |
| رموز الوصول الشخصية وإجراءات البث وعميل Python المضمَّن | [الوصول عبر API وعميل Python](docs/guide/api-and-client.md) |
| ربط التتبّع و LangSmith و Langfuse و Monocle | [التتبّع وقابلية المراقبة](docs/guide/observability.md) |
| مخاطر النشر ونموذج صلاحيات المسؤول وتوصيات الأمان | [إشعار الأمان](docs/guide/security.md) |

## النماذج الموصى بها

&rlm;DeerFlow محايد تجاه النماذج — فهو يعمل مع أي نموذج لغة كبير (LLM) ينفّذ واجهة API المتوافقة مع OpenAI. ومع ذلك، يقدّم أفضل أداء مع النماذج التي تدعم ما يلي:

- **نوافذ سياق طويلة** (100 ألف رمز أو أكثر) للبحث العميق والمهام متعددة الخطوات
- **قدرات الاستدلال** للتخطيط التكيفي وتفكيك المهام المعقدة
- **المدخلات متعددة الوسائط** لفهم الصور والفيديو
- **استخدام قوي للأدوات** لاستدعاء موثوق للدوال (function calling) وإنتاج مخرجات منظمة

## مزيد من التوثيق

- &rlm;[Install.md](Install.md) - تعليمات الإعداد المكتوبة لوكلاء البرمجة
- [مرجع التهيئة](backend/docs/CONFIGURATION.md) - كل خيار في `config.yaml`
- [بنية الواجهة الخلفية](backend/README.md) - بنية الواجهة الخلفية ومرجع API
- [مشاركة المحادثات](docs/guide/sharing.md) - لقطات تنتهي صلاحيتها، وروابط الملفات ومعاينتها، ونسخ مساحة العمل
- [نظرة عامة على البنية](docs/ARCHITECTURE.md) - كيف تتكامل الخدمات معًا
- [دليل المساهمة](CONTRIBUTING.md) - بيئة التطوير وسير العمل والاختبارات
- [سجل التغييرات](CHANGELOG.md) - ملاحظات الإصدار

## ⚠️ إشعار الأمان

يستطيع DeerFlow تنفيذ الأوامر وقراءة الملفات وكتابتها. وهو مصمَّم للعمل في بيئة محلية موثوقة، كما أن حساب مسؤول Gateway يعادل تنفيذ الكود على المضيف. قبل نشره على خادم أو إتاحته على شبكة، اقرأ [إشعار الأمان](docs/guide/security.md) كاملًا و [SECURITY.md](SECURITY.md).

موافقة الأدوات أثناء التشغيل معطّلة افتراضيًا. ويحذّر Gateway عند بدء التشغيل إذا كانت معطّلة. راجع [المهارات والأدوات](docs/guide/skills-and-tools.md) لمعرفة كيفية التهيئة.

## المساهمة

نرحّب بالمساهمات! يرجى الاطلاع على [CONTRIBUTING.md](CONTRIBUTING.md) لمعرفة إعداد التطوير وسير العمل والإرشادات.

## الترخيص

هذا المشروع مفتوح المصدر ومتاح بموجب [ترخيص MIT](LICENSE).

## شكر وتقدير

بُني DeerFlow على الأعمال المذهلة لمجتمع المصادر المفتوحة. نحن ممتنون جدًا لجميع المشاريع والمساهمين الذين جعلت جهودهم DeerFlow ممكنًا. وبحق، نقف على أكتاف العمالقة.

نود أن نعرب عن خالص تقديرنا للمشاريع التالية على مساهماتها القيّمة:

- &rlm;**[LangChain](https://github.com/langchain-ai/langchain)**: إطارها المتميز يشغّل تفاعلاتنا مع نماذج اللغة الكبيرة وسلاسلها، ويتيح تكاملًا سلسًا ووظائف واسعة.
- **[LangGraph](https://github.com/langchain-ai/langgraph)**: نهجها المبتكر في تنسيق الوكلاء المتعددين كان له دور محوري في تمكين سير العمل المتقدم في DeerFlow.

تجسّد هذه المشاريع القوة التحويلية للتعاون في المصادر المفتوحة، ونحن فخورون بالبناء على أسسها.

### المساهمون الرئيسيون

شكرًا من القلب للمؤلفين الأساسيين لـ `DeerFlow`، الذين أحيت رؤيتهم وشغفهم وتفانيهم هذا المشروع:

- **[Daniel Walnut](https://github.com/hetaoBackend/)**
- **[Henry Li](https://github.com/magiccube/)**

إن التزامكم الراسخ وخبرتكم كانا القوة الدافعة وراء نجاح DeerFlow. ويشرّفنا أن تقودوا هذه الرحلة.

## تاريخ النجوم

[![Star History Chart](https://star-history.dera.page/svg?repos=bytedance/deer-flow&type=Date)](https://star-history.dera.page/#bytedance/deer-flow&Date)

</div>
