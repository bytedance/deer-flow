"use client";

import ChatPage from "@/components/workspace/chats/chat-page";
import { ChatProviders } from "@/components/workspace/chats/chat-providers";

export default function ProjectChat({ projectId }: { projectId: string }) {
  return (
    <ChatProviders>
      <ChatPage inlineProjectId={projectId} />
    </ChatProviders>
  );
}
