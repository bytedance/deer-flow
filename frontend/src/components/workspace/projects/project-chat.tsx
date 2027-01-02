"use client";

import ChatPage from "@/components/workspace/chats/chat-page";
import { ChatProviders } from "@/components/workspace/chats/chat-providers";

export default function ProjectChat({
  projectId,
  isVisible,
}: {
  projectId: string;
  isVisible: boolean;
}) {
  return (
    <ChatProviders>
      <ChatPage inlineProjectId={projectId} isVisible={isVisible} />
    </ChatProviders>
  );
}
