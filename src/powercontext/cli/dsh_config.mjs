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

// Read configuration using the installed DSH's parser and patch algorithm.
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { dirname, extname, isAbsolute, join, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const plugin = 'powercontext-dsh'
const petPackage = 'dsh-pet'
const petAdapter = 'powercontext-dsh-pet'
class InspectionError extends Error {
  constructor(reason, location = '') {
    super(reason)
    this.location = location
  }
}
function fail(reason, location) { throw new InspectionError(reason, location) }
function read(location, action) {
  try { return action() } catch (error) {
    if (error instanceof InspectionError) throw error
    fail('Cannot read or compose DSH configuration', location)
  }
}
function isExpression(value) { return value && typeof value === 'object' && '__jsExpr' in value }

function installation(executable) {
  const real = realpathSync(executable)
  // npm/pnpm Windows shims live beside node_modules; Unix bins are symlinks
  // into the package. Resolve from the selected CLI, never the working directory.
  const candidates = [join(dirname(executable), 'node_modules', '@deepseek-ai', 'dsh', 'package.json')]
  // pnpm and user launchers may be scripts rather than symlinks. Read only a
  // literal quoted lib/bin.js path; never execute or source launcher contents.
  if (statSync(real).size < 65536) {
    const text = readFileSync(real, 'utf8')
    for (const match of text.matchAll(/["']([^"'\r\n]*[\\/]lib[\\/]bin\.js)["']/g)) {
      const path = match[1].replace(/^(?:%~dp0|%dp0%|\$basedir|\$\{basedir\})[\\/]?/, dirname(executable) + '/')
      if (path.includes('$') || path.includes('%') || !existsSync(path)) continue
      candidates.push(join(dirname(dirname(realpathSync(path))), 'package.json'))
    }
  }
  for (let dir = dirname(real); dirname(dir) !== dir; dir = dirname(dir)) {
    candidates.push(join(dir, 'package.json'))
  }
  for (const file of candidates) {
    if (!existsSync(file)) continue
    try {
      if (JSON.parse(readFileSync(file, 'utf8')).name === '@deepseek-ai/dsh') return file
    } catch { /* A parent manifest need not belong to DSH. */ }
  }
  fail('Cannot locate the installed DSH package from its CLI; use a supported npm/pnpm DSH installation')
}

// The bundle list native DSH writes when it initializes an absent profile. `dsh plugin` uses the shipped
// template or, for any other name, the default bundles; Desktop's profile is initialized only by Desktop.
// DSH 0.2.2 moved both lists from dsh-app-boot to dsh-official-bundles.
async function initialBundles(boot, require, bootPath, profile, prospective) {
  let lists = boot.PROFILE_TEMPLATES ? boot : undefined
  for (const resolver of lists ? [] : [require, createRequire(bootPath)]) {
    try {
      lists = await import(pathToFileURL(resolver.resolve('@deepseek-ai/dsh-official-bundles')).href)
      break
    } catch { /* Older installations expose the lists through dsh-app-boot or not at all. */ }
  }
  // Only a template the installation ships counts: a name such as `constructor` must not select an
  // inherited object property, and native DSH gives such a name the default bundles.
  const templates = lists?.PROFILE_TEMPLATES
  const template = templates && Object.hasOwn(templates, profile) ? templates[profile] : undefined
  if (template) return template.bundles ?? template
  if (prospective && profile !== 'desktop') return lists?.DEFAULT_PROFILE_BUNDLES
  return undefined
}

async function inspect(executable, home, profile, prospective, desktopAnchor, requireInstalled, inspectPet) {
  const anchor = desktopAnchor || installation(executable)
  if (desktopAnchor) {
    const manifest = read(anchor, () => JSON.parse(readFileSync(anchor, 'utf8')))
    if (manifest.name !== '@deepseek-ai/dsh') fail('Invalid Desktop runtime manifest', anchor)
  }
  const require = createRequire(anchor)
  // These are the selected host's APIs, not dependencies of the plugin being installed.
  // Resolving a different copy from PowerContext would inspect a different host contract.
  let boot, bootPath
  try {
    bootPath = require.resolve('@deepseek-ai/dsh-app-boot')
    boot = await import(pathToFileURL(bootPath).href)
  }
  catch { fail('Installed DSH cannot provide its dsh-app-boot configuration APIs; upgrade or reinstall DSH', anchor) }
  for (const name of ['readProfileManifest', 'resolveBundleDir', 'loadOverlayPatches', 'composeEntries']) {
    if (typeof boot[name] !== 'function') fail(`Installed DSH does not expose ${name}; upgrade or reinstall DSH`, anchor)
  }
  const dir = join(home, 'profiles', profile)
  const manifestPath = join(dir, 'package.json')
  const manifest = existsSync(manifestPath)
    ? read(manifestPath, () => boot.readProfileManifest('powercontext', dir))
    : undefined
  const bundles = manifest
    ? manifest.dsh?.profile?.bundles ?? []
    : await initialBundles(boot, require, bootPath, profile, prospective)
  if (!Array.isArray(bundles) || bundles.some(name => typeof name !== 'string')) {
    fail('Cannot determine the DSH profile bundle list', manifestPath)
  }
  if (requireInstalled && !bundles.includes(plugin)) fail('PowerContext is not enabled in this profile', manifestPath)
  const { layers, skippedBundles, memoryProtocol } = typeof boot.loadProfileDirectory === 'function'
    ? nativeBundleLayers(boot, anchor, dir, bundles, manifest)
    : legacyBundleLayers(boot, anchor, dir, bundles)
  // Expose the future plugin id to user patches before native installation.
  if (!bundles.includes(plugin) && prospective) layers.push([{ insert: [{ id: plugin, name: plugin, config: {} }] }])
  const userFiles = [join(dir, 'cordis.patch.yml'), join(home, 'cordis.patch.yml')]
  for (const file of userFiles) {
    if (existsSync(file)) layers.push(read(file, () => boot.loadOverlayPatches('powercontext', file)))
  }
  const warnings = []
  const rows = read(dir, () => boot.composeEntries(layers, warning => warnings.push(warning)))
  if (warnings.some(warning => warning.includes(plugin))) fail('A PowerContext patch could not be applied', dir)
  const matches = []
  const petRows = new Map([[petPackage, []], [petAdapter, []]])
  let includeApi, parseIncludeYaml
  const includeStack = new Set()
  async function includeEntries(config, baseUrl, location) {
    if (!config || typeof config !== 'object' || Array.isArray(config) || '__jsExpr' in config
      || typeof config.path !== 'string' || !config.path) {
      fail('Native DSH include path must be static before setup', location)
    }
    const file = read(location, () => fileURLToPath(new URL(config.path, baseUrl)))
    if (!['.yaml', '.yml', '.json'].includes(extname(file))) {
      fail('Native DSH includes must use readable YAML or JSON files before setup', location)
    }
    if (!existsSync(file)) {
      // Do not let Include.initial create a tree after preflight accepted it.
      fail('Native DSH include file must exist before setup; materialize it first', file)
    }
    const canonical = read(file, () => realpathSync(file))
    if (includeStack.has(canonical)) fail('Native DSH include tree contains a cycle', file)
    if (config.patches != null && !Array.isArray(config.patches)) {
      fail('Native DSH include patches must be a static list before setup', file)
    }
    // Include is an EntryGroup: the native Loader passes its config through
    // without interpolating !!js. Require static patch structure while keeping
    // ordinary plugin config expressions for the owning plugin to evaluate.
    for (const patch of config.patches ?? []) {
      if (!patch || typeof patch !== 'object' || Array.isArray(patch) || isExpression(patch)
        || [patch.id, patch.name, patch.group].some(isExpression)
        || (patch.insert != null && !Array.isArray(patch.insert))) {
        fail('Native DSH include patch structure must be static before setup', file)
      }
    }
    if (!includeApi) {
      try {
        const nativeRequire = createRequire(bootPath)
        const includePath = nativeRequire.resolve('@deepseek-ai/cordis-plugin-include')
        includeApi = await import(pathToFileURL(includePath).href)
        // Use the selected loader's YAML dialect, including its unevaluated !!js nodes.
        if (typeof includeApi.parseEntryYaml === 'function') {
          parseIncludeYaml = includeApi.parseEntryYaml
        } else if (includeApi.entryListSchema) {
          const yaml = createRequire(includePath)('js-yaml')
          parseIncludeYaml = text => yaml.load(text, { schema: includeApi.entryListSchema })
        }
      } catch {
        fail('Installed DSH cannot provide its native include inspection APIs; upgrade or reinstall DSH', location)
      }
      if (typeof includeApi.applyEntryPatches !== 'function' || !parseIncludeYaml) {
        fail('Installed DSH cannot provide its native include inspection APIs; upgrade or reinstall DSH', location)
      }
    }
    const entries = read(file, () => {
      const text = readFileSync(file, 'utf8')
      const data = extname(file) === '.json' ? JSON.parse(text)
        : parseIncludeYaml(text)
      if (!Array.isArray(data)) fail('Native DSH include file must contain an entry list', file)
      // Include patches target this tree, not the outer profile's entries.
      // Include 1.2 returns the entry list alongside its patch ownership index.
      const patched = includeApi.applyEntryPatches(data, config.patches, () => {})
      const entries = Array.isArray(patched) ? patched : patched?.data
      if (!Array.isArray(entries)) fail('Cannot inspect the patched DSH include entries', file)
      return entries
    })
    return { entries, file, canonical, baseUrl: new URL('.', pathToFileURL(file)).href }
  }
  async function visit(entries, disabled = false, conditional = false,
    baseUrl = pathToFileURL(dir + '/').href, location = dir) {
    for (const row of entries) {
      if (!row || typeof row !== 'object' || Array.isArray(row) || '__jsExpr' in row) {
        fail('DSH plugin entries must be static mappings before setup', location)
      }
      if ([row.id, row.name, row.group].some(isExpression)) {
        fail('DSH plugin identity must be static before setup', location)
      }
      const dynamicDisabled = isExpression(row.disabled)
      const conditionalEntry = conditional || dynamicDisabled
      const unavailable = disabled || (!dynamicDisabled && Boolean(row.disabled))
      if (inspectPet) {
        for (const [name, found] of petRows) {
          if (row.id === name || row.name === name) {
            found.push(conditionalEntry || row.name !== name ? 'ambiguous' : unavailable ? 'disabled' : 'enabled')
          }
        }
      }
      if (row.id === plugin || row.name === plugin) {
        if (row.id !== plugin || row.name !== plugin || unavailable || conditionalEntry) {
          fail('PowerContext is renamed, disabled, or conditionally enabled in DSH', location)
        }
        matches.push(row)
      }
      if (row.name === '@deepseek-ai/cordis-plugin-include' || row.name === 'cordis:include') {
        if (unavailable && !conditionalEntry) continue
        const tree = await includeEntries(row.config, baseUrl, location)
        includeStack.add(tree.canonical)
        try { await visit(tree.entries, unavailable, conditionalEntry, tree.baseUrl, tree.file) }
        finally { includeStack.delete(tree.canonical) }
      } else if (row.group || row.name === '@deepseek-ai/cordis-plugin-group' || row.name === 'cordis:group') {
        if (!Array.isArray(row.config)) fail('DSH group children must be a static entry list before setup', location)
        await visit(row.config, unavailable, conditionalEntry, baseUrl, location)
      }
    }
  }
  await visit(rows)
  if (matches.length > 1) fail('Multiple PowerContext entries make the DSH transport ambiguous', dir)
  if (!matches.length && (requireInstalled || prospective || bundles.includes(plugin))) {
    fail('The composed DSH profile does not contain PowerContext', dir)
  }
  const config = matches[0]?.config ?? {}
  if (!config || typeof config !== 'object' || Array.isArray(config) || '__jsExpr' in config) {
    fail('PowerContext config is not a static object', dir)
  }
  const settings = memoryProtocol === undefined ? {} : { memoryProtocol }
  for (const [key, type] of [['baseUrl', 'string'], ['allowInsecureHttp', 'boolean']]) {
    if (config[key] === undefined) continue
    if (typeof config[key] !== type || (type === 'string' && !config[key].trim())) {
      fail(`PowerContext ${key} must be a static ${type}; dynamic transport expressions cannot be checked`, dir)
    }
    settings[key] = config[key]
  }
  if (inspectPet) {
    settings.petPackages = {}
    for (const [name, found] of petRows) {
      const file = join(dir, 'node_modules', name, 'package.json')
      const pkg = existsSync(file) ? read(file, () => JSON.parse(readFileSync(file, 'utf8'))) : undefined
      settings.petPackages[name] = {
        version: pkg?.name === name && typeof pkg.version === 'string' ? pkg.version : null,
        entry: found.length > 1 ? 'ambiguous' : found[0] ?? 'missing',
      }
    }
  }
  return { settings, warnings: skippedBundles }
}

// Older hosts load every listed bundle and have no native bundle selection API.
function legacyBundleLayers(boot, anchor, dir, bundles) {
  const manifestPath = join(dir, 'package.json')
  const exemptions = typeof boot.readProfileVersionExemptions === 'function'
    ? read(dir, () => boot.readProfileVersionExemptions(dir)) : {}
  const skippedBundles = []
  let memoryProtocol
  function bundle(name, packageDir) {
    const file = join(packageDir, 'package.json')
    const metadata = read(file, () => boot.readProfileManifest('powercontext', packageDir))
    if (name === plugin) memoryProtocol = metadata.powercontext?.memoryProtocol
    if (typeof boot.evaluatePluginCompatibility === 'function') {
      const issue = read(file, () => boot.evaluatePluginCompatibility(metadata, exemptions))
      if (issue && !issue.exempted) {
        if (name === plugin) fail('PowerContext is incompatible with the installed DSH; resolve its version compatibility', file)
        // Native DSH omits incompatible bundle layers. Composing their patches after
        // merely warning would validate transport settings the host will never use.
        skippedBundles.push(`DSH skipped an incompatible profile bundle; its patches were not applied: ${file}`)
        return []
      }
    }
    let files
    if (typeof boot.bundlePatchPaths === 'function') {
      files = read(file, () => boot.bundlePatchPaths(packageDir, metadata.dsh?.bundle))
    } else {
      // Older DSH releases accept one patch path, not the newer list form.
      const patch = metadata.dsh?.bundle?.patch
      if (typeof patch !== 'string' || !patch) fail('DSH bundle has no supported patch declaration', file)
      files = [join(packageDir, patch)]
    }
    return files.flatMap(path => read(path, () => boot.loadOverlayPatches('powercontext', path)))
  }
  const layers = bundles.map(name => {
    const packageDir = read(manifestPath, () => boot.resolveBundleDir('powercontext', name, anchor, dir))
    return bundle(name, packageDir)
  })
  return { layers, skippedBundles, memoryProtocol }
}

function nativeBundleLayers(boot, anchor, dir, bundles, manifest) {
  const manifestPath = join(dir, 'package.json')
  // DSH normalizes retired bundles by rewriting package.json. Keep that
  // write inside an isolated profile and resolve packages from the real one.
  const snapshot = read(dir, () => mkdtempSync(join(tmpdir(), 'powercontext-dsh-inspect-')))
  function resolveBundle(name, profileDir) {
    let packageDir
    try { packageDir = boot.resolveBundleDir('powercontext', name, anchor, profileDir) }
    catch (error) {
      const missing = `powercontext: cannot resolve profile bundle ${JSON.stringify(name)} from the dsh installation or `
      if (error instanceof Error && error.message.startsWith(missing)) return undefined
      fail('Installed DSH cannot resolve bundle metadata; inspect its installation and permissions', manifestPath)
    }
    if (typeof packageDir !== 'string' || !isAbsolute(packageDir)
      || !read(manifestPath, () => statSync(packageDir, { throwIfNoEntry: false })?.isDirectory())) {
      fail('Installed DSH returned an unsupported bundle path; upgrade or reinstall DSH', anchor)
    }
    return packageDir
  }
  try {
    const resolved = new Map()
    const installBundles = new Set()
    const profileBundles = new Set()
    for (const name of new Set(bundles)) {
      if (!/^(?:@[\w-][\w.-]*\/)?[\w-][\w.-]*$/.test(name)) {
        fail('DSH bundle names must be package identifiers', manifestPath)
      }
      const packageDir = resolveBundle(name, dir)
      if (packageDir === undefined) {
        // Shadow packages in ancestors of the temporary profile. DSH can
        // still retire this name or skip it as a bundle with no metadata.
        const target = join(snapshot, 'node_modules', name)
        read(manifestPath, () => {
          mkdirSync(target, { recursive: true })
          writeFileSync(join(target, 'package.json'), '{}', { mode: 0o600 })
        })
        installBundles.add(name)
      } else {
        // Keep installation precedence. Bundles requiring the original profile
        // anchor must also read patches from their original package paths.
        const selected = resolveBundle(name, snapshot) === packageDir ? installBundles : profileBundles
        selected.add(name)
        resolved.set(name, packageDir)
      }
    }
    let compatibility
    try { compatibility = readFileSync(join(dir, 'compatibility.json')) }
    catch { /* The native reader treats an unreadable file as no exemptions. */ }
    if (compatibility !== undefined) {
      read(dir, () => writeFileSync(join(snapshot, 'compatibility.json'), compatibility, { mode: 0o600 }))
    }
    const loaded = new Map()
    const skipped = new Map()
    for (const [bundleAnchor, selected] of [[anchor, installBundles], [manifestPath, profileBundles]]) {
      if (!selected.size) continue
      const metadata = {
        ...manifest,
        dsh: { ...manifest?.dsh, profile: { ...manifest?.dsh?.profile, bundles: [...selected] } },
      }
      read(manifestPath, () => writeFileSync(join(snapshot, 'package.json'), JSON.stringify(metadata), { mode: 0o600 }))
      const composition = read(dir, () => boot.loadProfileDirectory('powercontext', snapshot, bundleAnchor, { userLayer: false }))
      const reportedSkips = composition?.skippedBundles
      if (!Array.isArray(composition?.layers)
        || composition.layers.some(layer => !Array.isArray(layer?.patches) || !selected.has(layer.packageName)
          || !resolved.has(layer.packageName) || layer.packageDir !== resolved.get(layer.packageName))
        || (reportedSkips !== undefined && (!Array.isArray(reportedSkips)
          || reportedSkips.some(entry => !selected.has(entry?.packageName) || typeof entry.reason !== 'string')))) {
        fail('Installed DSH does not expose the expected profile composition; upgrade or reinstall DSH', anchor)
      }
      for (const layer of composition.layers) loaded.set(layer.packageName, layer)
      if (reportedSkips === undefined) {
        // Early loaders either throw for an unavailable bundle or omit its layer
        // without returning skip details. Strict loader errors still propagate.
        for (const name of selected) {
          if (!loaded.has(name)) skipped.set(name, '')
        }
      } else {
        for (const { packageName, reason } of reportedSkips) skipped.set(packageName, reason)
      }
    }
    const skippedBundles = bundles.filter(name => skipped.has(name)).map(packageName => {
      const incompatible = /incompatible with (?:@deepseek-ai\/)?dsh\b/.test(skipped.get(packageName))
      if (packageName === plugin) fail(incompatible
        ? 'PowerContext is incompatible with the installed DSH; resolve its version compatibility'
        : 'PowerContext cannot be loaded by the installed DSH; check host compatibility and reinstall its bundle', manifestPath)
      // Native reasons may include patch contents; report only the bundle name.
      return `DSH skipped ${incompatible ? 'an incompatible profile' : 'a profile'} bundle; its patches were not applied: ${packageName}`
    })
    const powercontext = loaded.get(plugin)
    const memoryProtocol = powercontext
      ? read(manifestPath, () => boot.readProfileManifest('powercontext', powercontext.packageDir)).powercontext?.memoryProtocol
      : undefined
    return {
      layers: bundles.filter(name => loaded.has(name)).map(name => loaded.get(name).patches),
      skippedBundles,
      memoryProtocol,
    }
  } finally {
    try { rmSync(snapshot, { recursive: true, force: true, maxRetries: 3 }) }
    catch { /* Temporary-file cleanup must not replace the inspection result. */ }
  }
}

try {
  const [executable, home, profile, prospective, desktopAnchor, requireInstalled, inspectPet] = process.argv.slice(2)
  const result = await inspect(resolve(executable), resolve(home), profile, prospective === 'true', desktopAnchor, requireInstalled === 'true', inspectPet === 'true')
  process.stdout.write(JSON.stringify(result))
} catch (error) {
  // Native parser messages and stacks can include credentials or whole YAML rows.
  process.stdout.write(JSON.stringify({ error: error instanceof InspectionError
    ? { reason: error.message, location: error.location }
    : { reason: 'Cannot inspect the installed DSH configuration APIs', location: '' } }))
  process.exitCode = 1
}
