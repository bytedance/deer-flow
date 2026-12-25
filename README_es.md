[English](README.md) | [中文](README_zh.md) | [日本語](README_ja.md) | [Français](README_fr.md) | [Русский](README_ru.md) | [Português](README_pt.md) | [한국어](README_ko.md) | Español

[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](backend/pyproject.toml)
[![Node.js](https://img.shields.io/badge/Node.js-22%2B-339933?logo=node.js&logoColor=white)](Makefile)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

<a href="https://trendshift.io/repositories/14699" target="_blank"><img src="https://trendshift.io/api/badge/repositories/14699" alt="bytedance%2Fdeer-flow | Trendshift" style="width: 250px; height: 55px;" width="250" height="55"/></a>
> El 28 de febrero de 2026, DeerFlow llegó al 🏆 n.º 1 de GitHub Trending tras el lanzamiento de la versión 2. ¡Un millón de gracias a nuestra increíble comunidad, esto es gracias a ustedes! 💪🔥

DeerFlow (**D**eep **E**xploration and **E**fficient **R**esearch **Flow**) es un **super agent harness** de código abierto que coordina **subagentes**, **memoria** y **sandboxes** para hacer casi cualquier cosa, con la ayuda de **skills extensibles**.

https://github.com/user-attachments/assets/a8bcadc4-e040-4cf2-8fda-dd768b999c18

> [!NOTE]
> **DeerFlow 2.0 se reescribió desde cero.** No comparte código con la v1. Si buscas el framework original de Deep Research, se mantiene en la [rama `1.x`](https://github.com/bytedance/deer-flow/tree/main-1.x), donde las contribuciones siguen siendo bienvenidas. El desarrollo activo pasó a la versión 2.0.

## Sitio web oficial

Conoce más y mira **demos reales** en nuestro [**sitio web oficial**](https://deerflow.tech).
Los casos de estudio de la página principal se abren en modo de solo lectura, sin necesidad de iniciar sesión.

## Proyectos hermanos

<img width="446" height="280" alt="image" align="middle" src="https://github.com/user-attachments/assets/077edef4-d560-41af-bb0d-d0a5f14fcc20" />

- [**LLM Space**](https://github.com/deer-flow/llm-space) - Nuestra arma secreta detrás de DeerFlow: una sola herramienta de escritorio para crear prototipos de agentes, inspeccionar cada paso del harness, reproducir fallos y medir el rendimiento.

## BytePlus Agent Plan

- Una sola clave para LLM, imágenes y presentaciones de Seedream y video de Seedance 2.5
- [BytePlus Agent Plan](https://www.byteplus.com/en/activity/agentplan?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow)
- [中国大陆地区请点击这里](https://www.volcengine.com/activity/codingplan?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow)

## InfoQuest

DeerFlow integra ahora el conjunto de herramientas inteligentes de búsqueda y rastreo web desarrollado por BytePlus: [InfoQuest (se puede probar gratis en línea)](https://docs.byteplus.com/en/docs/InfoQuest/What_is_Info_Quest)

<a href="https://docs.byteplus.com/en/docs/InfoQuest/What_is_Info_Quest" target="_blank">
  <img
    src="https://sf16-sg.tiktokcdn.com/obj/eden-sg/hubseh7bsbps/20251208-160108.png"   alt="InfoQuest_banner"
  />
</a>

---

## Configuración con un agente en una sola línea

Si usas Claude Code, Codex, Cursor, Windsurf u otro agente de programación, puedes darle las instrucciones de configuración en una sola frase:

```text
Help me clone DeerFlow if needed, then bootstrap it for local development by following https://raw.githubusercontent.com/bytedance/deer-flow/main/Install.md
```

Ese prompt está pensado para agentes de programación. Le indica al agente que clone el repositorio si hace falta, que use Docker cuando esté disponible y que termine mostrando el siguiente comando exacto y la configuración que aún te falte aportar.

## Inicio rápido

```bash
git clone https://github.com/bytedance/deer-flow.git
cd deer-flow
make setup          # asistente interactivo: escribe config.yaml y .env (unos 2 minutos)
```

Después, inicia DeerFlow con Docker (recomendado) o ejecútalo en local:

```bash
# Docker
make docker-init    # descarga la imagen del sandbox (una vez, o cuando se actualice)
make docker-start   # inicia los servicios
```

```bash
# Desarrollo local
make check          # comprueba Node.js 22+, pnpm, uv y nginx
make install
make dev
```

Los comandos locales usan la versión de pnpm fijada en `frontend/package.json`. Si en
`PATH` hay otra versión global de pnpm, usan Corepack cuando está disponible; si no,
avisan de la diferencia de versiones antes de instalar las dependencias del frontend.

Ejecuta `make doctor` después de configurar las credenciales del modelo. Si detecta
claves de API de ejemplo, marca la configuración como incompleta; sustitúyelas por
claves reales antes de probar llamadas al modelo.

Abre http://localhost:2026.

- Todas las opciones de configuración, proveedores y configuración manual: [Configuración](docs/guide/configuration.md)
- Detalles de Docker, recursos necesarios, actualizaciones, modos de arranque y despliegue en producción: [Ejecutar la aplicación](docs/guide/deployment.md)
- Actualizar un prefijo personalizado de la caché de checkpoints en Redis: [Actualización de la caché del historial de checkpoints en Redis](docs/guide/deployment.md#redis-checkpoint-history-cache-upgrade)
- Para ejecutarlo en un servidor o exponerlo fuera de localhost, lee primero el [Aviso de seguridad](docs/guide/security.md)

## De Deep Research a super agent harness

DeerFlow empezó como un framework de Deep Research y la comunidad lo llevó mucho más allá. Desde su lanzamiento, los desarrolladores lo han usado para mucho más que investigar: construir pipelines de datos, generar presentaciones, crear paneles y automatizar flujos de contenido. Cosas que nunca imaginamos.

Eso nos enseñó algo importante: DeerFlow no era solo una herramienta de investigación. Era un **harness**, un entorno de ejecución que da a los agentes la infraestructura para hacer trabajo de verdad.

Así que lo reconstruimos desde cero.

DeerFlow 2.0 ya no es un framework que tienes que ensamblar. Es un super agent harness listo para usar y totalmente extensible. Está construido sobre LangGraph y LangChain e incluye todo lo que un agente necesita desde el primer momento: sistema de archivos, memoria, skills, ejecución en sandbox y la capacidad de planificar y lanzar subagentes para tareas complejas de varios pasos.

Úsalo tal cual. O desármalo y hazlo tuyo.

## Guías

Cada guía es la referencia completa de su tema. Abre la que necesites.

| Tema | Guía |
| --- | --- |
| Modelos, proveedores, `config.yaml`, variables de entorno | [Configuración](docs/guide/configuration.md) |
| Búsqueda web de DeepSeek, modo de razonamiento y fragmentos citados | [Búsqueda web de DeepSeek](backend/docs/CONFIGURATION.md#deepseek-web-search) |
| Filtros de fuentes para la búsqueda web con DDG | [Filtros de fuentes de DuckDuckGo](backend/docs/CONFIGURATION.md#duckduckgo-source-filters) |
| Docker, desarrollo local, actualizaciones, despliegue en producción | [Ejecutar la aplicación](docs/guide/deployment.md) |
| Herramientas de archivos del espacio de trabajo, proveedores de shell aislada, archivos subidos y resultados | [Sandbox](docs/guide/sandbox.md) |
| Máquinas boxd, copias limitadas de resultados y reintentos de limpieza | [Proveedor de sandbox boxd](backend/packages/harness/deerflow/community/boxd_sandbox/README.md) |
| Sandboxes en la nube de BytePlus veFaaS, plano de control SigV4 y montajes TOS opcionales | [Proveedor de sandbox veFaaS](backend/packages/harness/deerflow/community/vefaas_sandbox/README.md) |
| Skills, herramientas integradas, flujos de trabajo con scripts, integración con Claude Code | [Skills y herramientas](docs/guide/skills-and-tools.md) |
| Servidores MCP y manejo de imágenes según el modelo | [Servidor MCP](docs/guide/mcp.md), [Resultados con imágenes](backend/docs/MCP_SERVER.md#image-results-and-model-capabilities) |
| Subagentes, delegación de tareas e historial opcional de checkpoints en SQLite | [Subagentes](docs/guide/subagents.md), [Inspeccionar el historial de subagentes de un hilo](docs/guide/subagents.md#inspect-one-threads-child-history), [Restricciones de herramientas](docs/guide/subagents.md#tool-restrictions), [Recuperación por lotes y diagnóstico de resultados](backend/docs/BATCH_CONTINUATION.md#conservative-recovery-opt-in) |
| Extensiones publicadas e instalación | [Directorio de extensiones](examples/README.md#published-extensions) |
| Equipos de agentes, persistencia en SQLite/PostgreSQL y comportamiento al apagar | [Extensión de equipos de agentes](https://github.com/deer-flow/deerflow-extension-agent-teams#readme) |
| Memoria a largo plazo | [Memoria a largo plazo](docs/guide/memory.md) |
| Backend de memoria OpenViking y entorno de ejecución OpenViking SuperAgent | [Integración con OpenViking](docs/OPENVIKING.md) |
| Objetivos de sesión, compactación del contexto, contadores de tareas pendientes, notas de tareas, decisiones basadas en evidencia | [Contexto, objetivos y decisiones del agente](docs/guide/context.md) |
| Recuperación de conocimiento privado (RAGFlow) | [Recuperación de conocimiento privado](docs/guide/knowledge-retrieval.md) |
| Control del navegador por parte del agente | [Control del navegador](docs/guide/browser-control.md) |
| Proyectos, instrucciones, estante de documentos | [Proyectos](docs/guide/projects.md) |
| Tareas programadas | [Tareas programadas](docs/guide/scheduled-tasks.md) |
| Feishu, Slack, Telegram, Discord, DingTalk y otros canales de mensajería | [Canales de mensajería](docs/guide/im-channels.md) |
| Webhooks de GitHub y configuración de herramientas | [Agentes activados por eventos de GitHub](backend/docs/GITHUB_AGENTS.md) |
| Archivos adjuntos, descargas y vistas previas de Office | [Vistas previas de archivos](docs/guide/file-previews.md) |
| Panel de uso de tokens, espacio de trabajo, archivo de chats | [Interfaz del espacio de trabajo](docs/guide/workspace.md) |
| Interfaz de terminal | [Interfaz de terminal (TUI)](docs/guide/tui.md) |
| Tokens de acceso personal, acciones de streaming, cliente de Python integrado | [Acceso a la API y cliente de Python](docs/guide/api-and-client.md) |
| Correlación de trazas, LangSmith, Langfuse, Monocle | [Trazas y observabilidad](docs/guide/observability.md) |
| Riesgos del despliegue, modelo de administración, recomendaciones de seguridad | [Aviso de seguridad](docs/guide/security.md) |

## Modelos recomendados

DeerFlow no depende de un modelo concreto: funciona con cualquier LLM que implemente la API compatible con OpenAI. Aun así, rinde mejor con modelos que ofrezcan:

- **Ventanas de contexto largas** (más de 100 000 tokens) para investigación profunda y tareas de varios pasos
- **Capacidad de razonamiento** para planificar de forma adaptativa y dividir problemas complejos
- **Entradas multimodales** para comprender imágenes y video
- **Buen uso de herramientas** para llamadas a funciones y salidas estructuradas fiables

## Más documentación

- [Install.md](Install.md) - Instrucciones de configuración escritas para agentes de programación
- [Referencia de configuración](backend/docs/CONFIGURATION.md) - Todas las opciones de `config.yaml`
- [Arquitectura del backend](backend/README.md) - Arquitectura del backend y referencia de la API
- [Compartir conversaciones](docs/guide/sharing.md) - Copias con caducidad, enlaces y vistas previas de archivos, y copias del espacio de trabajo
- [Visión general de la arquitectura](docs/ARCHITECTURE.md) - Cómo encajan los servicios
- [Guía de contribución](CONTRIBUTING.md) - Entorno de desarrollo, flujo de trabajo y pruebas
- [Registro de cambios](CHANGELOG.md) - Notas de las versiones

## ⚠️ Aviso de seguridad

DeerFlow puede ejecutar comandos y leer y escribir archivos. Está diseñado para funcionar en un entorno local de confianza, y una cuenta de administrador del Gateway equivale a poder ejecutar código en el host. Antes de desplegarlo en un servidor o exponerlo a una red, lee el [Aviso de seguridad](docs/guide/security.md) completo y [SECURITY.md](SECURITY.md).

La aprobación de herramientas en tiempo de ejecución está desactivada por defecto. Cuando está desactivada, el Gateway lo avisa al arrancar. Consulta [Skills y herramientas](docs/guide/skills-and-tools.md) para configurarla.

## Cómo contribuir

¡Las contribuciones son bienvenidas! Consulta [CONTRIBUTING.md](CONTRIBUTING.md) para preparar el entorno de desarrollo y conocer el flujo de trabajo y las normas.

## Licencia

Este proyecto es de código abierto y está disponible bajo la [licencia MIT](LICENSE).

## Agradecimientos

DeerFlow se apoya en el increíble trabajo de la comunidad de código abierto. Agradecemos profundamente a todos los proyectos y colaboradores que lo han hecho posible. De verdad, vamos a hombros de gigantes.

Queremos dar las gracias en especial a estos proyectos por sus valiosas aportaciones:

- **[LangChain](https://github.com/langchain-ai/langchain)**: Su excelente framework impulsa nuestras interacciones con LLM y nuestras cadenas, y hace que todo se integre sin problemas.
- **[LangGraph](https://github.com/langchain-ai/langgraph)**: Su enfoque innovador para coordinar varios agentes ha sido clave para hacer posibles los flujos de trabajo avanzados de DeerFlow.

Estos proyectos son un ejemplo del poder transformador de la colaboración en código abierto, y estamos orgullosos de construir sobre sus cimientos.

### Colaboradores principales

Un agradecimiento de corazón a los autores principales de `DeerFlow`, cuya visión, pasión y dedicación han dado vida a este proyecto:

- **[Daniel Walnut](https://github.com/hetaoBackend/)**
- **[Henry Li](https://github.com/magiccube/)**

Su compromiso constante y su experiencia han sido el motor del éxito de DeerFlow. Es un honor tenerlos al frente de este camino.

## Historial de estrellas

[![Star History Chart](https://star-history.dera.page/svg?repos=bytedance/deer-flow&type=Date)](https://star-history.dera.page/#bytedance/deer-flow&Date)
