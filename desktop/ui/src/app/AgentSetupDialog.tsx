/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

import {
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { isTauri } from "@tauri-apps/api/core";
import { openUrl } from "@tauri-apps/plugin-opener";
import { ArrowUpRight, ChevronRight, Copy, Info } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogBody,
  DialogClose,
  DialogCloseButton,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Field,
  FieldDescription,
  FieldError,
  FieldLabel,
} from "@/components/ui/field";
import { Textarea } from "@/components/ui/textarea";
import type { Language } from "./messages";
import {
  agentCatalog,
  agentName,
  guideUrl,
  promptEndpoint,
  setupPrompt,
  type AgentId,
  type CardHost,
} from "./agent-catalog";

export function AgentLink({
  href,
  language,
  children,
}: {
  href: string;
  language: Language;
  children: ReactNode;
}) {
  const [failed, setFailed] = useState(false);
  return (
    <>
      <Button asChild variant="text">
        <a
          href={href}
          target="_blank"
          rel="noreferrer"
          onClick={(event) => {
            if (!isTauri()) return;
            event.preventDefault();
            setFailed(false);
            void openUrl(href).catch(() => setFailed(true));
          }}
        >
          {children}
          <ArrowUpRight aria-hidden="true" />
        </a>
      </Button>
      {failed && (
        <FieldError role="alert" className="wrap-anywhere">
          {language === "zh"
            ? "无法打开链接，请在浏览器中访问"
            : "Could not open the link. Visit in a browser"}{" "}
          {href}
        </FieldError>
      )}
    </>
  );
}

type Props = {
  language: Language;
  endpoint?: string | null;
  initialHost?: CardHost;
  exclude?: readonly CardHost[];
  onClose: () => void;
};

export function AgentSetupDialog({
  language,
  endpoint,
  initialHost,
  exclude = [],
  onClose,
}: Props) {
  const [host, setHost] = useState<AgentId | undefined>(initialHost);
  const searchInput = useRef<HTMLInputElement>(null);
  const [query, setQuery] = useState("");
  const keyword = query.trim().toLowerCase();
  const choices = (Object.keys(agentCatalog) as AgentId[]).filter(
    (id) =>
      (id === "generic" || !exclude.includes(id)) &&
      agentName(id, language).toLowerCase().includes(keyword),
  );
  const title = useRef<HTMLHeadingElement>(null);
  const lastChoice = useRef<AgentId>(undefined);
  const previousButton = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    if (lastChoice.current) (host ? title : previousButton).current?.focus();
  }, [host]);
  const zh = language === "zh";
  const close = zh ? "关闭" : "Close";
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle tabIndex={-1} ref={title}>
            {host
              ? zh
                ? `${agentName(host, language)} 接入提示词`
                : `Setup prompt for ${agentName(host, language)}`
              : exclude.length
                ? zh
                  ? "接入其他 Agent"
                  : "Connect another Agent"
                : zh
                  ? "接入 Agent"
                  : "Connect Agent"}
          </DialogTitle>
          <DialogCloseButton label={zh ? "关闭弹窗" : "Close dialog"} />
        </DialogHeader>
        {host ? (
          <PromptPreview
            key={JSON.stringify([host, endpoint, language])}
            language={language}
            host={host}
            endpoint={endpoint}
            onBack={initialHost ? undefined : () => setHost(undefined)}
          />
        ) : (
          <>
            <DialogBody>
              <DialogDescription>
                {zh
                  ? "选择你正在使用的 Agent，生成对应的接入提示词。"
                  : "Choose the Agent you use to get its setup prompt."}
              </DialogDescription>
              <Input
                ref={searchInput}
                type="search"
                aria-label={zh ? "搜索 Agent" : "Search Agents"}
                placeholder={zh ? "搜索 Agent 名称" : "Search by Agent name"}
                value={query}
                onChange={(event) => setQuery(event.target.value)}
              />
              {!choices.length && (
                <p role="status">
                  {zh ? "没有匹配的 Agent。" : "No matching Agents."}
                  <Button
                    variant="text"
                    onClick={() => {
                      setQuery("");
                      searchInput.current?.focus();
                    }}
                  >
                    {zh ? "清空搜索" : "Clear search"}
                  </Button>
                </p>
              )}
              <div className="agent-picker">
                {choices.map((id) => (
                  <Button
                    variant="outline"
                    key={id}
                    ref={id === lastChoice.current ? previousButton : undefined}
                    className="h-auto justify-start gap-3 px-3 py-3.5 text-left whitespace-normal"
                    onClick={() => {
                      lastChoice.current = id;
                      setHost(id);
                    }}
                  >
                    <img
                      src={agentCatalog[id].icon}
                      alt=""
                      width={28}
                      height={28}
                    />
                    <span className="grow">{agentName(id, language)}</span>
                    <ChevronRight
                      className="text-muted-foreground"
                      aria-hidden="true"
                    />
                  </Button>
                ))}
              </div>
              <p className="m-0 flex items-start gap-2 text-muted-foreground">
                <Info size={16} className="shrink-0" aria-hidden="true" />
                {zh
                  ? "这里只生成提示词，不会在你的电脑上安装或修改插件。"
                  : "This only generates a prompt. Desktop won’t install or change plugins."}
              </p>
            </DialogBody>
            <DialogFooter>
              <DialogClose asChild>
                <Button variant="outline">{close}</Button>
              </DialogClose>
            </DialogFooter>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}

function PromptPreview({
  host,
  language,
  endpoint,
  onBack,
}: Pick<Props, "language" | "endpoint"> & {
  host: AgentId;
  onBack?: () => void;
}) {
  const [include, setInclude] = useState(false);
  const [copy, setCopy] = useState<"idle" | "pending" | "copied" | "failed">(
    "idle",
  );
  const address = promptEndpoint(endpoint);
  const prompt = setupPrompt(
    host,
    language,
    include ? address?.base : undefined,
  );
  const zh = language === "zh";
  const id = useId();
  const copyLabel = zh ? "复制提示词" : "Copy prompt";
  const copiedLabel = zh ? "已复制" : "Copied";
  async function copyPrompt() {
    setCopy("pending");
    try {
      await navigator.clipboard.writeText(prompt);
      setCopy("copied");
    } catch {
      setCopy("failed");
    }
  }
  return (
    <>
      <DialogBody>
        <DialogDescription>
          {zh
            ? "将提示词粘贴到你正在使用的客户端。复制不会安装插件或建立连接。"
            : "Paste this prompt into the client you use. Copying does not install a plugin or establish a connection."}
        </DialogDescription>
        <Field>
          <FieldLabel htmlFor={id}>
            {zh ? "提示词预览" : "Prompt preview"}
          </FieldLabel>
          <Textarea
            readOnly
            id={id}
            value={prompt}
            rows={10}
            spellCheck={false}
          />
        </Field>
        {address && (
          <Field>
            <FieldLabel className="flex min-h-8 cursor-pointer items-center gap-2">
              <Checkbox
                checked={include}
                disabled={copy === "pending"}
                aria-describedby={
                  address.loopback ? id + "-loopback" : undefined
                }
                onCheckedChange={(value) => {
                  setInclude(value === true);
                  setCopy("idle");
                }}
              />
              <span className="wrap-anywhere">
                {zh ? "包含服务地址" : "Include service address"} {address.base}
              </span>
            </FieldLabel>
            {address.loopback && (
              <FieldDescription id={id + "-loopback"}>
                {zh
                  ? "回环地址指向运行该客户端的电脑，可能不是这台电脑。"
                  : "A loopback address points to the computer running the client, which may be a different machine."}
              </FieldDescription>
            )}
          </Field>
        )}
        <div>
          <AgentLink language={language} href={guideUrl(host, language)}>
            {zh ? "查看接入指南" : "View integration guide"}
          </AgentLink>
        </div>
        {copy === "failed" && (
          <FieldError role="alert" className="wrap-anywhere">
            {zh
              ? "复制失败，请选中预览文字手动复制。"
              : "Could not copy. Select the preview and copy it manually."}
          </FieldError>
        )}
      </DialogBody>
      <DialogFooter>
        {onBack && (
          <Button variant="outline" onClick={onBack}>
            {zh ? "更换 Agent" : "Change Agent"}
          </Button>
        )}
        <Button
          onClick={() => {
            if (copy !== "pending") void copyPrompt();
          }}
          aria-disabled={copy === "pending"}
        >
          <Copy aria-hidden="true" />
          {copy === "copied" ? copiedLabel : copyLabel}
        </Button>
        <span className="sr-only" role="status">
          {copy === "copied" ? copiedLabel : ""}
        </span>
      </DialogFooter>
    </>
  );
}
