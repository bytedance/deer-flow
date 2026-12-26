import { config } from "dotenv";
import fs from "fs";
import path from "path";

import { demoDirectoryName } from "../src/core/threads/demo-directory.js";

export async function main() {
  const url = new URL(process.argv[2]);
  const threadId = url.pathname.split("/").pop();
  if (
    !threadId ||
    /[^A-Za-z0-9_-]/.test(threadId) ||
    threadId.length > 64 ||
    /^(con|prn|aux|nul|com[1-9]|lpt[1-9])$/i.test(threadId)
  ) {
    throw new Error("The URL must end with a valid thread ID.");
  }
  const directory = demoDirectoryName(threadId);
  const host = url.host;
  const apiURL = new URL(
    `/api/langgraph/threads/${threadId}/history`,
    `${url.protocol}//${host}`,
  );
  const response = await fetch(apiURL, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      limit: 10,
    }),
  });

  if (!response.ok)
    throw new Error(`Could not load history (HTTP ${response.status}).`);
  const data = (await response.json())[0];
  if (!data) {
    console.error("No data found");
    return;
  }

  const historyId = data.thread_id ?? data.checkpoint?.thread_id;
  if (historyId !== undefined && historyId !== threadId) {
    throw new Error("History does not identify the requested thread.");
  }
  const title = data.values.title;
  const home = path.resolve(
    process.env.DEER_FLOW_HOME || "../backend/.deer-flow",
  );
  const backendRootPath = path.join(home, "threads", directory);
  if (
    fs.existsSync(path.join(home, "threads")) &&
    !fs.existsSync(path.join(home, ".global-thread-directories-v1"))
  ) {
    throw new Error(
      "Upgrade the Gateway thread data root before exporting its attachments.",
    );
  }

  const demos = path.resolve(process.cwd(), "public/demo/threads");
  fs.mkdirSync(demos, { recursive: true });
  const rootPath = path.join(demos, directory);
  const replacing = fs.existsSync(rootPath);
  if (replacing) {
    const existing = JSON.parse(
      fs.readFileSync(path.join(rootPath, "thread.json"), "utf8"),
    );
    if (
      !fs.readdirSync(demos).includes(directory) ||
      (existing.thread_id ?? existing.checkpoint?.thread_id) !== threadId
    ) {
      throw new Error(
        "Existing demo directory has a different or unknown thread owner.",
      );
    }
  }
  const staging = fs.mkdtempSync(path.join(demos, ".demo-"));
  const next = path.join(staging, "next");
  const previous = path.join(staging, "previous");
  try {
    fs.mkdirSync(next);
    fs.writeFileSync(
      path.join(next, "thread.json"),
      JSON.stringify({ ...data, thread_id: threadId }, null, 2),
    );
    copyFolder("user-data/outputs", next, backendRootPath);
    copyFolder("user-data/uploads", next, backendRootPath);
    if (replacing) fs.renameSync(rootPath, previous);
    try {
      fs.renameSync(next, rootPath);
    } catch (error) {
      if (replacing && !fs.existsSync(rootPath))
        fs.renameSync(previous, rootPath);
      throw error;
    }
    if (replacing) fs.rmSync(previous, { recursive: true });
  } finally {
    // Preserve the previous export if a concurrent publisher prevented rollback.
    if (!fs.existsSync(previous)) fs.rmSync(staging, { recursive: true });
  }
  console.info(`Saved demo "${title}" to ${rootPath}`);
}

function copyFolder(relPath, rootPath, backendRootPath) {
  const outputsPath = path.resolve(backendRootPath, relPath);
  if (fs.existsSync(outputsPath)) {
    fs.cpSync(outputsPath, path.resolve(rootPath, relPath), {
      recursive: true,
    });
  }
}

config();
main();
