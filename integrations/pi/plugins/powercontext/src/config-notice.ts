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

import type { ExtensionContext } from '@earendil-works/pi-coding-agent'

const SAVED_FILE = 'saved client configuration (POWERCONTEXT_CLIENT_CONFIG_FILE, default '
  + '~/.config/powercontext/clients.json)'
/** The variables that select the Server URL, in the order `resolveTransport` reads them; the saved URL comes after. */
const SERVER_URL_VARIABLES = [
  'POWERCONTEXT_PI_BASE_URL',
  'POWERCONTEXT_PI_SERVER_URL',
  'POWERCONTEXT_PI_ENDPOINT',
  'POWERCONTEXT_CLIENT_SERVER_URL',
]

/**
 * The errors that loading the configuration raises, each with the text to show. Every pattern matches a whole message
 * of fixed text and setting names, so an error that carries a rejected value, a path, or file contents never matches.
 * The text adds what the error leaves out: the setting's name, the accepted values, or where the setting comes from.
 */
const REASONS: ReadonlyArray<readonly [RegExp, string]> = [
  [
    /^(POWERCONTEXT_[A-Z_]+ must be a boolean)(?: \(true\/false, 1\/0, yes\/no, on\/off\))?$/,
    '$1 (true/false, 1/0, yes/no, on/off)',
  ],
  [/^(POWERCONTEXT_[A-Z_]+ must be an integer between \d+ and \d+)$/, '$1'],
  [/^(POWERCONTEXT_[A-Z_]+ must not exceed POWERCONTEXT_[A-Z_]+)$/, '$1'],
  [/^PowerContext context assembly must be a JSON object$/, 'POWERCONTEXT_PI_CONTEXT_ASSEMBLY must be a JSON object'],
  [
    // The loader uses this name for the selected URL, wherever it comes from; `configurationWarning` corrects it.
    /^(POWERCONTEXT_PI_BASE_URL must (?:be a valid HTTP\(S\) URL|use HTTP or HTTPS|not contain credentials, a query, or a fragment))$/,
    '$1',
  ],
  [
    /^(POWERCONTEXT_PI_BASE_URL must use HTTPS outside loopback); explicitly enable allow_insecure_http to permit plaintext HTTP$/,
    '$1, unless POWERCONTEXT_PI_ALLOW_INSECURE_HTTP=true permits plaintext HTTP',
  ],
  [/^Unable to read PowerContext client configuration$/, `The ${SAVED_FILE} cannot be read`],
  [/^PowerContext client configuration (must be valid JSON|must have version 1)$/, `The ${SAVED_FILE} $1`],
  [/^PowerContext client configuration hosts must be an object$/, `hosts in the ${SAVED_FILE} must be an object`],
  [/^PowerContext saved host configuration must be an object$/, `The pi entry in the ${SAVED_FILE} must be an object`],
  [
    /^PowerContext saved server_url must be a non-empty string$/,
    `server_url in the ${SAVED_FILE} must be a non-empty string`,
  ],
  [
    // The loader uses this name only for the saved URL, which it checks even when a variable overrides it.
    /^PowerContext server URL must (be a valid HTTP\(S\) URL|use HTTP or HTTPS|not contain credentials, a query, or a fragment)$/,
    `server_url in the ${SAVED_FILE} must $1`,
  ],
  [/^allow_insecure_http must be a boolean$/, `allow_insecure_http in the ${SAVED_FILE} must be true or false`],
]

/** The setting that the selected Server URL comes from. The default URL is valid, so it never needs a name. */
function selectedServerUrl(env: NodeJS.ProcessEnv): string {
  return SERVER_URL_VARIABLES.find((name) => env[name]?.trim()) ?? `server_url in the ${SAVED_FILE}`
}

/** The warning for an error raised while loading the configuration from `env`. An unknown error is never quoted. */
export function configurationWarning(error: unknown, env: NodeJS.ProcessEnv = process.env): string {
  const message = error instanceof Error ? error.message : ''
  const known = REASONS.find(([pattern]) => pattern.test(message))
  const reason = known
    ? message.replace(...known).replace(/^POWERCONTEXT_PI_BASE_URL/, selectedServerUrl(env))
    : 'The configuration could not be loaded'
  return `The PowerContext extension is off for this session. ${reason}. Correct it, then restart Pi.`
}

/**
 * Shows the warning through Pi's UI. Print and JSON modes have none, so there it goes to standard error, where Pi also
 * writes extension errors; standard output carries only the answer or the JSON events.
 */
export function showConfigurationWarning(ctx: Pick<ExtensionContext, 'hasUI' | 'ui'>, warning: string): void {
  if (ctx.hasUI) ctx.ui.notify(warning, 'warning')
  else console.warn(warning)
}
