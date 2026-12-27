import {
  BookOpenIcon,
  BotIcon,
  ChartNoAxesCombinedIcon,
  CodeIcon,
  CompassIcon,
  FileSearchIcon,
  FileTextIcon,
  GithubIcon,
  ImageIcon,
  MicIcon,
  PaletteIcon,
  PresentationIcon,
  RocketIcon,
  SearchIcon,
  ShieldCheckIcon,
  SparklesIcon,
  VideoIcon,
  type LucideIcon,
} from "lucide-react";

import type { Skill } from "@/core/skills/type";

// Curated card summaries, not copies of the runtime skill descriptions.
// Keep keys aligned with skills/public; the catalog contract test checks this.
export const builtinSkillPresentation: Readonly<
  Record<string, { title: string; description: string; icon: LucideIcon }>
> = {
  "deep-research": {
    title: "深度研究",
    description: "围绕复杂问题检索、交叉验证资料，整理成有据可查的研究报告。",
    icon: SearchIcon,
  },
  "data-analysis": {
    title: "数据分析",
    description: "分析表格与结构化数据，发现规律，并用图表清晰呈现结论。",
    icon: ChartNoAxesCombinedIcon,
  },
  "academic-paper-review": {
    title: "学术论文审阅",
    description: "梳理论文的方法、贡献与不足，生成结构化评审和改进建议。",
    icon: BookOpenIcon,
  },
  "ppt-generation": {
    title: "演示文稿",
    description: "将想法与资料组织成完整的演示文稿，让内容更清晰、更易表达。",
    icon: PresentationIcon,
  },
  "frontend-design": {
    title: "前端设计",
    description: "设计并实现网页与交互界面，兼顾视觉表达和实际使用体验。",
    icon: CodeIcon,
  },
  "image-generation": {
    title: "图像创作",
    description: "根据描述生成图片，把构思变成可直接查看和使用的视觉素材。",
    icon: ImageIcon,
  },
  "podcast-generation": {
    title: "播客制作",
    description: "将资料和主题整理成播客内容，完成从脚本到音频的创作。",
    icon: MicIcon,
  },
  "skill-creator": {
    title: "技能创建",
    description: "把你的工作方法整理成可复用技能，帮助 Agent 掌握新的任务。",
    icon: SparklesIcon,
  },
  "skill-reviewer": {
    title: "技能审阅",
    description: "检查技能包的质量与潜在问题，给出可执行的改进建议。",
    icon: ShieldCheckIcon,
  },
  "systematic-literature-review": {
    title: "系统文献综述",
    description: "系统检索和整理研究文献，梳理主题、证据与尚待解决的问题。",
    icon: FileSearchIcon,
  },
  bootstrap: {
    title: "智能体初始化",
    description:
      "通过对话了解你的偏好，生成专属的 SOUL.md，定义 AI 伙伴的身份与个性。",
    icon: BotIcon,
  },
  "chart-visualization": {
    title: "图表可视化",
    description:
      "从多种图表类型中选择最合适的一种，把数据转化为清晰直观的图表。",
    icon: ChartNoAxesCombinedIcon,
  },
  "claude-to-deerflow": {
    title: "连接 DeerFlow",
    description:
      "通过 API 与 DeerFlow 对话、委派研究任务，并管理模型、技能与记忆。",
    icon: BotIcon,
  },
  "code-documentation": {
    title: "代码文档",
    description: "为代码与项目生成 README、API 参考、架构说明和开发者指南。",
    icon: FileTextIcon,
  },
  "consulting-analysis": {
    title: "咨询分析",
    description: "围绕市场、行业与竞争格局开展分析，产出咨询级研究报告。",
    icon: ChartNoAxesCombinedIcon,
  },
  "find-skills": {
    title: "查找技能",
    description: "发现并安装适合当前任务的 Agent 技能，扩展可用能力。",
    icon: CompassIcon,
  },
  "github-deep-research": {
    title: "GitHub 深度研究",
    description: "多轮调研 GitHub 仓库，梳理时间线、指标与竞争格局并生成报告。",
    icon: GithubIcon,
  },
  "music-generation": {
    title: "音乐创作",
    description: "根据风格、情绪与歌词生成歌曲、配乐和主题曲。",
    icon: MicIcon,
  },
  "newsletter-generation": {
    title: "通讯写作",
    description: "调研并整理多方资讯，生成结构清晰、可直接发布的通讯与简报。",
    icon: FileTextIcon,
  },
  "surprise-me": {
    title: "惊喜时刻",
    description: "组合现有技能，创造意想不到的趣味体验与作品。",
    icon: SparklesIcon,
  },
  "vercel-deploy": {
    title: "Vercel 部署",
    description: "将应用与网站部署到 Vercel，快速获得可分享的预览链接。",
    icon: RocketIcon,
  },
  "video-generation": {
    title: "视频创作",
    description: "根据提示与参考图生成视频、产品广告和多镜头短片。",
    icon: VideoIcon,
  },
  "web-design-guidelines": {
    title: "网页设计审查",
    description: "按 Web 界面规范审查 UI 代码，指出可用性与无障碍问题。",
    icon: PaletteIcon,
  },
};

export function presentSkill(skill: Skill, locale: string) {
  const presentation =
    skill.category === "public" &&
    Object.hasOwn(builtinSkillPresentation, skill.name)
      ? builtinSkillPresentation[skill.name]
      : undefined;
  return {
    title: locale === "zh-CN" && presentation ? presentation.title : skill.name,
    description:
      locale === "zh-CN" && presentation
        ? presentation.description
        : skill.description,
    icon: presentation?.icon,
  };
}
