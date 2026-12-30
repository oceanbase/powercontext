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

import { ArrowUpRight, ChevronRight } from "lucide-react";
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type MouseEvent,
} from "react";
import { invoke, isTauri } from "@tauri-apps/api/core";
import { openUrl } from "@tauri-apps/plugin-opener";
import type { ActiveView } from "../generated/ipc";
import { Button } from "../components/ui/button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "../components/ui/select";
import { Switch } from "../components/ui/switch";
import { PageFeedback } from "../components/ui/feedback";
import { connectionErrorCode } from "./connection-messages";
import {
  desktopZoomLevels,
  supportsNativeDesktopPreferences,
  type useServiceNotifications,
  type DesktopPreferences,
} from "./desktop-preferences";
import { diagnosticsMessages } from "./diagnostics-messages";
import { messages } from "./messages";
import { ServerConfiguration } from "./ServerConfiguration";
import { RuntimeDiagnostics } from "./RuntimeDiagnostics";

const docs = {
  zh: "https://github.com/oceanbase/powercontext/blob/master/desktop/README.zh.md",
  en: "https://github.com/oceanbase/powercontext/blob/master/desktop/README.md",
};

function desktopLogin(enabled: boolean | null = null) {
  return invoke<boolean>("desktop_login", { enabled });
}

export function SettingsPage({
  preferences,
  onPreferenceChange,
  systemNotifications,
  zoomFailed = false,
  preview = false,
  active = null,
  endpoint,
  contextPending = false,
  diagnosticsOpen,
  onDiagnosticsOpenChange,
  onManageServices,
}: {
  preferences: DesktopPreferences;
  systemNotifications?: ReturnType<typeof useServiceNotifications>;
  zoomFailed?: boolean;
  preview?: boolean;
  active?: ActiveView | null;
  endpoint?: string;
  contextPending?: boolean;
  diagnosticsOpen?: boolean;
  onDiagnosticsOpenChange?: (open: boolean) => void;
  onManageServices?: () => void;
  onPreferenceChange: <Key extends keyof DesktopPreferences>(
    key: Key,
    value: DesktopPreferences[Key],
  ) => void;
}) {
  const { language, theme, zoom, notificationsEnabled, openDesktopAtLogin } =
    preferences;
  const zh = language === "zh";
  const dt = diagnosticsMessages[language];
  const unavailable = zh ? "当前版本暂不可用" : "Unavailable in this build";
  const zoomLabel = zh ? "界面缩放" : "Interface zoom";
  const [supportLinkFailed, setSupportLinkFailed] = useState(false);
  const [internalDiagnosticsOpen, setInternalDiagnosticsOpen] = useState(false);
  const isDiagnosticsOpen = diagnosticsOpen ?? internalDiagnosticsOpen;
  const setDiagnosticsOpen = useCallback(
    (next: boolean) => {
      if (diagnosticsOpen === undefined) setInternalDiagnosticsOpen(next);
      onDiagnosticsOpenChange?.(next);
    },
    [diagnosticsOpen, onDiagnosticsOpenChange],
  );
  const diagnosticsTriggerRef = useRef<HTMLButtonElement | null>(null);
  const restoreDiagnosticsFocusRef = useRef(false);
  const nativeSettings = !preview && supportsNativeDesktopPreferences();
  const [nativeLogin, setNativeLogin] = useState<boolean | null>(null);
  const [loginBusy, setLoginBusy] = useState(false);
  const [loginError, setLoginError] = useState<
    "verification" | "approval" | null
  >(null);
  const mountedRef = useRef(true);
  const loginRequestRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (!isDiagnosticsOpen && restoreDiagnosticsFocusRef.current) {
      restoreDiagnosticsFocusRef.current = false;
      diagnosticsTriggerRef.current?.focus();
    }
  }, [isDiagnosticsOpen]);

  const runLoginRequest = useCallback(
    async (
      request: () => Promise<boolean>,
      onSuccess: (actual: boolean) => void,
      { showBusy = true }: { showBusy?: boolean } = {},
    ) => {
      const requestId = ++loginRequestRef.current;
      if (showBusy) setLoginBusy(true);
      setLoginError(null);
      try {
        const actual = await request();
        if (!mountedRef.current || loginRequestRef.current !== requestId)
          return;
        onSuccess(actual);
      } catch (error) {
        if (!mountedRef.current || loginRequestRef.current !== requestId)
          return;
        setLoginError(
          connectionErrorCode(error) === "forbidden"
            ? "approval"
            : "verification",
        );
      } finally {
        if (
          showBusy &&
          mountedRef.current &&
          loginRequestRef.current === requestId
        ) {
          setLoginBusy(false);
        }
      }
    },
    [],
  );

  useEffect(() => {
    if (!nativeSettings) return;
    void runLoginRequest(
      () => desktopLogin(),
      (enabled) => setNativeLogin(enabled),
      { showBusy: false },
    );
    return () => {
      loginRequestRef.current += 1;
    };
  }, [nativeSettings, runLoginRequest]);

  function retryLoginRead() {
    if (loginBusy) return;
    return runLoginRequest(
      () => desktopLogin(),
      (enabled) => setNativeLogin(enabled),
    );
  }

  function updateLogin(enabled: boolean) {
    return runLoginRequest(
      () => desktopLogin(enabled),
      (actual) => {
        setNativeLogin(actual);
        setLoginError(actual === enabled ? null : "verification");
      },
    );
  }

  function openSupportLink(event: MouseEvent<HTMLAnchorElement>) {
    if (!isTauri()) return;
    event.preventDefault();
    setSupportLinkFailed(false);
    void openUrl(event.currentTarget.href).catch(() =>
      setSupportLinkFailed(true),
    );
  }

  if (isDiagnosticsOpen) {
    return (
      <RuntimeDiagnostics
        active={active}
        contextPending={contextPending}
        language={language}
        preview={preview}
        onBack={() => {
          restoreDiagnosticsFocusRef.current = true;
          setDiagnosticsOpen(false);
        }}
        onManageServices={onManageServices}
      />
    );
  }

  return (
    <div className="settings-page">
      <header className="settings-heading">
        <h2>{zh ? "设置" : "Settings"}</h2>
      </header>

      <section className="settings-section" aria-labelledby="general-settings">
        <h3 id="general-settings">{zh ? "通用" : "General"}</h3>
        <div className="settings-list settings-panel">
          <div className="settings-control-row">
            <span>
              <strong>{zh ? "语言" : "Language"}</strong>
              <small>
                {zh ? "选择界面显示语言" : "Choose the interface language"}
              </small>
            </span>
            <Select
              value={language}
              onValueChange={(value) =>
                onPreferenceChange("language", value as "zh" | "en")
              }
            >
              <SelectTrigger
                id="language"
                className="settings-select-trigger"
                aria-label={zh ? "语言" : "Language"}
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="zh">简体中文</SelectItem>
                <SelectItem value="en">English</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <div className="settings-control-row">
            <span>
              <strong>{zh ? "外观" : "Appearance"}</strong>
              <small>
                {zh ? "调整 Desktop 的显示主题" : "Change the Desktop theme"}
              </small>
            </span>
            <Select
              value={theme}
              onValueChange={(value) =>
                onPreferenceChange(
                  "theme",
                  value as DesktopPreferences["theme"],
                )
              }
            >
              <SelectTrigger
                id="theme"
                className="settings-select-trigger"
                aria-label={zh ? "外观" : "Theme"}
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="system">
                  {zh ? "跟随系统" : "System"}
                </SelectItem>
                <SelectItem value="light">{zh ? "浅色" : "Light"}</SelectItem>
                <SelectItem value="dark">{zh ? "深色" : "Dark"}</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <div className="settings-control-row">
            <span>
              <strong>{zoomLabel}</strong>
              {zoomFailed && (
                <small role="status">
                  {zh
                    ? "无法应用缩放比例。"
                    : "Could not apply the zoom level."}
                </small>
              )}
            </span>
            <Select
              value={zoom}
              onValueChange={(value) =>
                onPreferenceChange("zoom", value as DesktopPreferences["zoom"])
              }
            >
              <SelectTrigger
                className="settings-select-trigger"
                aria-label={zoomLabel}
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {desktopZoomLevels.map((level) => (
                  <SelectItem key={level} value={level}>
                    {level}%
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
        </div>
      </section>

      {active && !preview && !contextPending && isTauri() && (
        <ServerConfiguration
          key={active.generation}
          endpoint={endpoint}
          generation={active.generation}
          zh={zh}
        />
      )}
      <section className="settings-section" aria-labelledby="desktop-settings">
        <h3 id="desktop-settings">Desktop</h3>
        <div className="settings-list settings-panel">
          <div className="settings-control-row">
            <span>
              <strong>{zh ? "系统通知" : "System notifications"}</strong>
              <small>
                {preview || nativeSettings
                  ? zh
                    ? "Desktop 运行期间，连接的服务失联时通过系统通知提醒你。"
                    : "Receive a system notification when the connected service is lost while Desktop is running."
                  : unavailable}
              </small>
            </span>
            <Switch
              checked={
                preview
                  ? notificationsEnabled
                  : systemNotifications?.enabled === true
              }
              disabled={!preview && (!nativeSettings || !systemNotifications)}
              onCheckedChange={(checked) => {
                if (preview)
                  onPreferenceChange("notificationsEnabled", checked);
                else systemNotifications?.updateEnabled(checked);
              }}
              aria-label={zh ? "系统通知" : "System notifications"}
            />
          </div>
          <div className="settings-control-row">
            <span>
              <strong>
                {zh ? "登录时打开 Desktop" : "Open Desktop at login"}
              </strong>
              <small>
                {!preview && !nativeSettings
                  ? unavailable
                  : zh
                    ? "登录电脑后自动打开 Desktop，不会启动 PowerContext 服务"
                    : "Open Desktop when you sign in without starting the PowerContext service"}
              </small>
            </span>
            <Switch
              checked={preview ? openDesktopAtLogin : nativeLogin === true}
              disabled={!preview && (nativeLogin === null || loginBusy)}
              onCheckedChange={(checked) => {
                if (preview) onPreferenceChange("openDesktopAtLogin", checked);
                else void updateLogin(checked);
              }}
              aria-label={zh ? "登录时打开 Desktop" : "Open Desktop at login"}
            />
          </div>
        </div>
        {loginError === "approval" && (
          <PageFeedback
            compact
            kind="error"
            title={
              zh
                ? "需要在系统设置中允许登录启动"
                : "Allow login startup in System Settings"
            }
          >
            <p>
              {zh
                ? "请在“系统设置 → 通用 → 登录项与扩展”中允许 PowerContext Desktop。"
                : "Enable PowerContext Desktop in System Settings → General → Login Items & Extensions."}
            </p>
          </PageFeedback>
        )}
        {loginError === "verification" && (
          <PageFeedback
            compact
            kind="error"
            title={
              zh
                ? "无法核对系统的登录启动设置"
                : "Could not verify the system login setting"
            }
            action={
              nativeLogin === null ? (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={loginBusy}
                  onClick={() => void retryLoginRead()}
                >
                  {messages[language].retryRead}
                </Button>
              ) : undefined
            }
          />
        )}
      </section>

      <section className="settings-section" aria-labelledby="support-settings">
        <h3 id="support-settings">{zh ? "帮助与关于" : "Help and about"}</h3>
        <div className="settings-link-list settings-panel">
          <button
            ref={diagnosticsTriggerRef}
            type="button"
            onClick={() => setDiagnosticsOpen(true)}
          >
            <span>
              <strong>{dt.entryTitle}</strong>
              <small>{dt.entryDescription}</small>
            </span>
            <ChevronRight aria-hidden="true" />
          </button>
          <a
            href={docs[language]}
            target="_blank"
            rel="noreferrer"
            onClick={openSupportLink}
          >
            <span>
              <strong>{zh ? "使用帮助" : "Usage help"}</strong>
              <small>
                {zh
                  ? "查看连接服务、选择空间和使用记忆的说明"
                  : "Learn how to connect a service, choose a space, and use memories"}
              </small>
            </span>
            <ArrowUpRight aria-hidden="true" />
          </a>
          <a
            href="https://github.com/oceanbase/powercontext/issues"
            target="_blank"
            rel="noreferrer"
            onClick={openSupportLink}
          >
            <span>
              <strong>{zh ? "问题反馈" : "Report an issue"}</strong>
              <small>
                {zh
                  ? "向 PowerContext 项目反馈问题"
                  : "Send feedback to the PowerContext project"}
              </small>
            </span>
            <ArrowUpRight aria-hidden="true" />
          </a>
        </div>
        {supportLinkFailed && (
          <PageFeedback
            compact
            kind="error"
            title={zh ? "无法打开浏览器" : "Could not open the browser"}
          />
        )}
      </section>
    </div>
  );
}
