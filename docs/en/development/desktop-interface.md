---
title: "Desktop interface"
description: "Target screens, connection-state changes, and interaction rules for the current Desktop."
---

# Desktop interface

This document describes the target screens, state changes, and interaction rules for the Desktop
design dated 2026-11-19. The screenshots come from the current Tauri Desktop development preview in
Simplified Chinese and use frontend mock data. Mock data is for design review only. It does not mean
the corresponding backend capability is connected. The English interface uses the same layout, with
labels localized for that language.

Visual tokens, component states, and shared interaction rules live in `desktop/DESIGN.md`. This
document specifies what each page shows for a given data state.

## 1. Design goals

- Help the user understand the current context, “service → space → Agent → memory”, before acting.
- When nothing is connected, answer only “what to do next”. Do not show business content that cannot be used.
- After a connection exists, keep one page structure and let the data show an empty state, a list, details, or management actions.
- Local and remote services share the same information hierarchy and show only the management actions each one actually has.
- Use one compact, stable desktop layout. Do not keep a separate page implementation for each mock scenario.

## 2. Scope

| Connection | Module | Design state |
| --- | --- | --- |
| Disconnected | Home, Memories, Services & Agents | Guide the user to install a local service or connect an existing one |
| Connected | Home | Space with no Agent and no data; space with Agents and data |
| Connected | Memories | Empty list, populated list, side detail, expanded detail |
| Connected | Services & Agents | Local service, remote service, service actions, Agent actions, startup guidance, model configuration |
| Shared | Settings, check for updates, status refresh | Desktop preferences, native update dialogs, service and Agent status polling |

## 3. Disconnected: what to do next

### 3.1 Home

Home asks whether a usable service already exists and offers two mutually exclusive entries:

1. **Install on this computer**: start the local installation flow. The Chinese UI labels this entry “没有服务”.
2. **Connect an existing service**: connect a remote service or a service already running on this computer. The Chinese UI labels this entry “已有服务”.

Hide the service and space context in the top bar so the page does not show an empty menu or an internal concept. Keep the main content centered. The user does not need to learn implementation terms such as Server or Scope first.

![Disconnected Home asking whether a service exists, with install and connect choices](../../assets/desktop-interface/disconnected-home.png)

### 3.2 Memories

Memories cannot be read or written while disconnected. The Memories page uses the same connection gate: it says no memory space is accessible yet and offers “Install service” and “Connect service”. It does not show search, filters, an empty result list, or the record-memory entry. After the user connects a service and enters the default space, the page becomes the Memories workspace.

![Disconnected Memories explaining that no memory space is accessible, with install and connect actions](../../assets/desktop-interface/disconnected-memories.png)

### 3.3 Services and Agents

While disconnected, this module owns installation and connection. The service strip offers “Install service” and “Connect service”. The Agent cards and prompts in Section 6.4 remain available. The flows themselves stay inside their dialogs. Do not add an intermediate page:

- Local path: show the Ops plan with the Server version, address, paths and login startup setting for approval. Once installation finishes, verify Server readiness, connection identity and the exact public default Space before returning to Home.
- Existing-service path: collect the service address and authentication details. After the check succeeds, activate the connection. If the default space lookup is unavailable to the current identity, use the space picker to choose an authorized space.
- Show progress and errors in the dialog while it is open. After submitting an existing-service connection, you can close the dialog while verification continues. Desktop reports the result without reopening the dialog.
- A local operation can continue after the dialog closes. Choose **View local service operation** to reopen it. If Desktop reopens after an interruption, the dialog checks the retained operation before asking for approval of a recovery plan. If only the connection check failed, retry the connection from the dialog.

![Disconnected Services and Agents explaining that none are available, with install and connect actions](../../assets/desktop-interface/disconnected-services.png)

## 4. Connected: Home

### 4.1 Space with no Agent and no data

The top of Home shows the current service and space. Home offers the same setup guidance as Services & Agents. An unchecked connection tells us nothing about which Agents are installed. The memory overview on the right shows a real zero. The usage area explains that the period has no activity. Do not invent a trend.

![Connected Home with no Agent and no memories: empty overview, zero counts, and no activity](../../assets/desktop-interface/connected-home-empty.png)

### 4.2 Space with Agents and data

When the space has bound Agents and memory data, Home becomes an overview:

- The Agent list shows the name, connection status, project, last write time, and a management entry.
- The memory overview separates in-use and inactive counts.
- Usage shows token reduction, recall hits, active days, and activity for the selected period.
- Changing the period changes only the usage statistics. It does not change the current service or space.

![Connected Home with data: Agent list, memory overview, and 30-day usage](../../assets/desktop-interface/connected-home-overview.png)

## 5. Connected: Memories

### 5.1 List and filters

Memories is a list. Search, status, source, sort, and record-memory stay fixed at the top. A row shows only the summary, recall count, and last-used time needed to choose an item. Do not stack detail tags in the list.

- Search locates specific content.
- Status distinguishes “In use” and “Inactive”.
- Source distinguishes manual entry and automatic extraction.
- Sort supports recently created, recently used, and recall count.
- When nothing matches, keep the same page structure and show an empty result for the current filters.

![Memory list with search, status, source, sort, and summary rows](../../assets/desktop-interface/memories-list.png)

### 5.2 Side detail

Selecting a row opens a detail panel on the right and keeps the list on the left, so the user can move through items. The panel shows the memory content, source excerpts, and basic status. `Esc` or the close button returns to the list and restores focus to the original row.

If the active connection no longer verifies its identity, clear the old memory list and details. When a save has an uncertain outcome, keep the submitted text and original service and space in a read-only recovery view for the current window. The user confirms a check of that target before sending the same text again. Display the space ID in both the picker and the save confirmation so spaces with the same name are distinguishable.

![Memory side detail with the list on the left and content plus source excerpts on the right](../../assets/desktop-interface/memories-detail-side.png)

### 5.3 Expanded detail

When there are many sources or the content is long, the detail can expand. The expanded body is for reading the content and sources. The right side gathers status, source, created time, last used, and recall count, and offers enable or disable. The top supports previous, next, and returning to the side panel.

![Expanded memory detail, with content and sources in the body and status plus enablement on the right](../../assets/desktop-interface/memories-detail-expanded.png)

## 6. Connected: Services and Agents

### 6.1 Local service

The local service region has three parts. Agent cards appear separately (Section 6.4).

1. **Service information**: type, running status, address, and more actions.
2. **Start automatically**: a local-service capability. It does not appear for a remote service.
3. **Model configuration**: separate status for the generation model and the embedding model.

Saved connections offer edit, check and remove actions. A confirmed Desktop-managed registration also offers the applicable start, stop and restart actions. On Windows, the managed service can enable or disable login startup. Desktop shows the current native plan before each change. **Remove service registration** stops and unregisters the service and preserves its installed runtime, configuration and memory data. Its confirmation states this scope. After the selected managed service restarts, Desktop checks the original identity and reopens the same Space if it remains accessible.

When the service manager confirms the registration is absent and the retained runtime and configuration are usable, choose **Register service** to review a new registration plan. If you write a memory draft during a background restart, Desktop asks before discarding it to reopen the Space. Declining keeps the draft and skips automatic reconnection.

![Local service with service information, associated Agents, automatic startup, and model configuration](../../assets/desktop-interface/local-service.png)

### 6.2 Model configuration

Model configuration has two paths:

- **Agent assistance**: choose the target Agent and copy a prompt that does not contain an API key. After the Agent finishes, Desktop checks the result.
- **Manual configuration**: enter the service address and API key, check connectivity, choose a model, and save.

The API key stays in Desktop secure storage. It does not enter the prompt, chat content, or an ordinary receipt. A failed check uses a semantic Alert and keeps what the user already entered.

![Model configuration on the Agent-assistance path, copying a prompt that contains no API key](../../assets/desktop-interface/model-configuration.png)

### 6.3 Remote service

The remote service strip shows the address, connection status and available service actions. Process control and start-on-login belong to the local service. Agent setup remains available independently of the selected service.

If this computer has no local service, the local region separately shows its empty state and install entry. Installation, process control, and start-on-login belong to the local service. They are not part of the remote service's own information.

![Remote service only: an empty local region, with the remote address, status, and no associated Agent](../../assets/desktop-interface/remote-service.png)

### 6.4 Agent connections

**Home** and **Services & Agents** always show [Codex](../docs/integrations/codex.md) and [MiniMax Code](../docs/integrations/minimax.md), even while detection is unavailable or the service is offline. Only a successful check can report a missing default configuration and show the official host installation link. Another profile may still exist. MCP configuration alone cannot confirm plugin enablement or memory use.

Desktop checks local defaults on entry, every 30 seconds while either page is open, and when focus returns. A focus refresh waits until at least ten seconds after the last check. Home checks the local service independently. An open health check stays active while its target remains unchanged. New checks and retries require current results. **Refresh** also requests host versions. If detection fails, the previous results stay visible with a stale indicator. A missing host in a partial response remains unconfirmed. A disabled plugin and a stopped local service have different labels. Desktop reports usage as unconfirmed until the service supports verified installation records.

1. Choose **Get setup prompt** on the host card, including when using another profile. For other clients, choose **Connect another Agent** and select the host. Choose **Other MCP-compatible Agent** explicitly for generic guidance.
2. Review the prompt. **Include service address** adds the active service base URL when available. A loopback address refers to the machine running the target client. Changing hosts clears this choice and the copy status.
3. **Copy prompt** copies exactly the preview. It leaves the configuration and connection status unchanged. Paste it into the intended session. Check the target and shared settings before approving changes. Authorize only through a trusted credential interface.
4. Save a memory and try finding it in a new session. Copying a prompt provides no evidence of a successful connection.

### 6.5 Check one Agent

When **Health check** appears on an Agent card, select it to check that host’s default configuration and the configured service. Only one check runs at a time. Closing the dialog cancels a pending check. Each probe has a 10-second limit and the entire request has a 20-second limit. Opening Desktop, switching windows and refreshing the cards do not start verification.

Codex runs with an isolated PowerContext MCP entry, excluding unrelated servers. It uses a saved credential only when the selected MCP entry references it. For npm installations Desktop starts the launcher with a locally verified Node executable. Refreshing an unchanged card keeps its health check open. MiniMax Code loads a disposable plugin snapshot and reads enablement from a copy of the local database and its write-ahead log. If the default directory or service address (including the path prefix) changes after discovery, Desktop stops the check. Refresh the Agent list before trying again. The check leaves host settings unchanged. A successful check shows neither a memory match nor use of a result by the model. To test recall, save a memory and look for it in a new session.

When the service is reachable, Desktop sends one MCP `initialize` request to the selected host’s configured service. It uses the host’s credential when present. The result distinguishes a request accepted with a credential from one accepted anonymously. An authentication failure (401) calls for a valid credential. For access denied (403), check the host’s permissions. If the service is unavailable, MCP access remains unchecked. A healthy service or a valid local credential file alone cannot establish access. Successful MCP initialization does not prove access to a particular scope or tool.

## 7. Settings

Settings holds Desktop preferences only. It does not mix in service or space configuration:

- Language: Simplified Chinese / English.
- Appearance: System / Light / Dark.
- System notifications: service failures, Agent failures, and version updates.
- Open Desktop at login: opens Desktop only. It does not start the PowerContext service.
- Help and about: Usage help and Report an issue.

![Settings with language, appearance, system notifications, open at login, and help](../../assets/desktop-interface/settings.png)

## 8. Other interactions

### 8.1 Check for updates

- Add “Check for Updates” to the platform's application menu.
- macOS and Windows use their own native update dialogs and system behavior.
- Checking, already up to date, update available, and check failed each need their own feedback.
- The current debug build does not include Sparkle.framework, so a debug preview screenshot is not acceptance evidence for the release update flow.

### 8.2 Service and Agent status refresh

- Desktop polls service and Agent status on an interval and refreshes when the application becomes focused again.
- Normal, checking, and failed states use a small dot beside the name. A failure uses the red status and does not switch to another page.
- A failed poll must not clear the last successful data. Keep the content and mark the status as failed.
- Connection and validation progress inside a dialog stays in that dialog. It does not rewrite page-level state.

## 9. Mock data

| Scenario | Example data | Purpose |
| --- | --- | --- |
| Disconnected | No connection profile and no active context | Verify the install and existing-service entries |
| Default space | Local service, default space, 0 memories, no Agent | Verify the connected empty state |
| OCP Product Development | 277 memories, Codex and Cursor, 30-day usage | Verify Home, the list, and details with data |
| Remote only | Team remote service, OCP Product Development, no local service | Verify that a remote service is managed on its own |

Every example name, address, time, and count is design mock data. The product renders these states from one data model. Do not create a separate business page for a mock scenario.

## 10. Acceptance checks

- Moving between disconnected and connected changes data state only. It does not return to an older page.
- After a service or space change, Home, Memories, and Services use the same context.
- Memory details open on the right by default. Expanding is the second reading mode of that detail.
- A remote-only connection shows a separate local install entry. An independently installed loopback connection has connection actions. Native lifecycle actions require a confirmed managed registration.
- Light and dark themes keep the same information structure. Status colors and illustration backgrounds use the theme tokens.
- Dialog titles are left-aligned. Fields, buttons, Alerts, and focus follow `desktop/DESIGN.md`.
- Keyboard access covers navigation, menus, filters, closing details, and dialogs. Screenshots do not replace keyboard or screen-reader acceptance.

## Implementation boundary

This is a design and interaction description. The development preview illustrates the full interface. Native availability depends on the build, platform and owning interface.

Native connection management supports checking, editing, and removing saved local and remote connections. A connection check verifies reachability, identity, and compatibility. Readiness requires a separate probe. Managed Server installation and service controls require a trusted [Ops provision](../docs/operate/local-server-ops.md#desktop-native-bridge) and supported platform. Opening the default Space additionally requires an exact [Server resource qualification](desktop-product-resources.md). A build without managed resources can still connect to an existing Server.

Open Desktop at login on Windows and macOS reads and changes the operating system registration for Desktop. This setting controls the Desktop application.

After a temporary outage, **Retry read** on Home verifies the original service identity and reopens the same space before loading statistics. On restart, Desktop automatically reopens the last space when the saved endpoint, Server deployment (`server_id`), signed-in identity, and space access still match. If the service is temporarily unreachable, Home offers **Retry**. If only space access has changed, Desktop keeps the verified service active and prompts you to choose another space from the top bar. If the service identity has changed or cannot be verified, Home explains why confirmation is needed and lets you confirm a saved service there (showing a service dropdown only when multiple saved services exist) or open **Manage connections**, then choose a space in the top bar. To activate a saved service manually from **Services & Agents**, choose **Use this connection** from its action menu, then select an authorized space. Quick Connect opens an accessible default space when available. **Check connection status** leaves the current service and space selection unchanged.

To find a space by name, open the space menu in the top bar and type any contiguous part of its title. The service searches all spaces you can list, so a match beyond the first page appears without paging. When you type with an input method, Desktop searches the committed text, and Enter, the arrow keys and Escape act on the input method until the text is committed. Each result shows its space ID below the title, so spaces with the same name stay distinguishable. While you search, the current space stays at the top under **Current space** when it does not match, and it is not counted as a result. Use the Up and Down arrow keys to move through the results and press Enter to switch. Pressing Enter in the search field switches directly only when exactly one space matches; otherwise it moves to the first match. Press Escape to close the menu without changing the current space. **Load more spaces** continues the same search, and editing or clearing the text starts again from the first page. Clearing the text restores the normal list. The menu distinguishes no matches, a failed request with **Try again**, and an identity without permission to list spaces. Without that permission, Desktop sends no list request.

If the space list is unavailable and you know an authorized space's full ID, choose **Select space by ID** in the space menu. This requires a connection that supports exact space lookup. The service checks your access before Desktop opens the space.

When changing the address of a Bearer connection, enter the credential for the new address. Desktop clears the credential typed for the previous address and keeps the credential's existing storage mode.
