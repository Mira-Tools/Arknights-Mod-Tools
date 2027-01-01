const fs = require('node:fs'), path = require('node:path'), crypto = require('node:crypto');
const { spawnSync } = require('node:child_process');
const root = path.resolve(__dirname, '..'), build = path.join(root, 'build'), dist = path.join(root, 'dist');
const python = process.env.QAQR_PYTHON || 'python';
function run(exe, args, options = {}) {
  const result = spawnSync(exe, args, { cwd: root, windowsHide: true, encoding: 'utf8', maxBuffer: 8 * 1024 * 1024, ...options });
  if (result.status !== 0) throw Error(result.error?.message || result.stderr || result.stdout || 'Build command failed');
  return result.stdout.trim();
}
function fresh(directory) {
  const resolved = path.resolve(directory);
  if (!resolved.startsWith(build + path.sep) && !resolved.startsWith(dist + path.sep)) throw Error('Unsafe build directory');
  if (fs.existsSync(resolved) && fs.lstatSync(resolved).isSymbolicLink()) throw Error('Linked build directory');
  fs.rmSync(resolved, { recursive: true, force: true }); fs.mkdirSync(resolved, { recursive: true });
}
function hash(file) { return crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex'); }
fs.mkdirSync(build, { recursive: true }); fs.mkdirSync(dist, { recursive: true });
const bot = ['-c', 'user.name=mira-publisher[bot]', '-c', 'user.email=338412940+mira-publisher[bot]@users.noreply.github.com', '-c', 'credential.helper='];
const dependencies = {};
for (const name of ['minhook', 'UnityPy', 'Ark-Unpacker']) {
  const directory = path.join(root, 'vendor', name);
  if (!fs.existsSync(directory)) throw Error('Initialize recursive submodules before building');
  dependencies[name] = run('git', [...bot, '-C', directory, 'rev-parse', 'HEAD']);
}
const pins = JSON.parse(fs.readFileSync(path.join(root, 'sources.json'), 'utf8'));
let sourceCommit = null;
try { sourceCommit = run('git', [...bot, 'rev-parse', 'HEAD']); } catch { /* An initial checkout can be built before its first commit. */ }
// <version of sources.json>.<commits on main>, as EFMR numbers its builds. A shallow checkout cannot count them.
const numbered = sourceCommit && run('git', [...bot, 'rev-parse', '--is-shallow-repository']) === 'false';
const version = numbered ? pins.version + '.' + run('git', [...bot, 'rev-list', '--count', '--first-parent', 'HEAD']) : undefined;
if (!version) console.warn('This checkout has no full history: the component gets no version number');
const sourceDirty = !!run('git', [...bot, 'status', '--porcelain', '--ignore-submodules=all']);
const vswhere = path.join(process.env['ProgramFiles(x86)'] || 'C:/Program Files (x86)', 'Microsoft Visual Studio/Installer/vswhere.exe');
const visualStudio = run(vswhere, ['-latest', '-products', '*', '-requires', 'Microsoft.VisualStudio.Component.VC.Tools.x86.x64', '-property', 'installationPath']);
if (!visualStudio) throw Error('Visual C++ x64 build tools are required');
const setup = path.join(visualStudio, 'VC/Auxiliary/Build/vcvars64.bat');
const output = run('cmd.exe', ['/d', '/s', '/c', `""${setup}" >nul && set"`], { windowsVerbatimArguments: true });
const compilerEnv = { ...process.env };
for (const line of output.split(/\r?\n/)) { const offset = line.indexOf('='); if (offset > 0) compilerEnv[line.slice(0, offset)] = line.slice(offset + 1); }
const cl = (compilerEnv.Path || compilerEnv.PATH).split(';').map(dir => path.join(dir, 'cl.exe')).find(file => fs.existsSync(file));
if (!cl) throw Error('MSVC compiler not found');
const objects = path.join(build, 'native');
fs.mkdirSync(objects, { recursive: true });
if (!process.argv.includes('--scale-only')) { fresh(objects); fresh(path.join(dist, 'loader')); }
function compile(sources, extra) {
  const split = extra.indexOf('/link');
  return run(cl, ['/nologo', '/O2', '/MT', '/utf-8', '/DUNICODE', '/D_UNICODE', '/DWIN32_LEAN_AND_MEAN', '/DNOMINMAX', '/Fonative\\', ...(split < 0 ? extra : extra.slice(0, split)), ...sources, ...(split < 0 ? [] : extra.slice(split))], { cwd: build, env: compilerEnv });
}
// Relative source paths and /pathmap keep local build paths out of our binaries.
const includes = ['/I../vendor/minhook/include', '/I../vendor/minhook/src', '/I../native', `/pathmap:${root}=/src`];
const common = ['/std:c++20', '/EHsc', ...includes];
// Only the texture encoder may use AVX2. It asks the processor before it does.
compile(['../native/bc7.cpp'], [...common, '/arch:AVX2', '/c']);
compile(['../native/lz4ak.cpp', '../native/preview_pixels.cpp', '../native/png.cpp'], [...common, '/I.', '/LD', '/Fenative/SpineScale.dll', 'native/bc7.obj', '/link', '/Brepro']);
// UnityPy's own extension reads objects about eight times as fast as its Python code. Linked with the
// static runtime, so that no copy of MSVCP140.dll is collected from wherever PATH leads.
const home = JSON.parse(run(python, ['-c', 'import json, sys, sysconfig; print(json.dumps([sysconfig.get_path("include"), sys.base_prefix]))']));
const boost = path.join(root, 'vendor/UnityPy/UnityPyBoost'), extension = path.join(objects, 'UnityPyBoost.pyd');
fs.mkdirSync(path.join(objects, 'boost'), { recursive: true });
run(cl, ['/nologo', '/O2', '/MT', '/std:c++20', '/EHsc', '/DNDEBUG', '/LD', '/I' + boost, '/I' + home[0], `/pathmap:${root}=/src`, '/Fonative\\boost\\', '/Fe' + extension,
  ...fs.readdirSync(boost).filter(name => name.endsWith('.cpp')).map(name => path.join(boost, name)), '/link', '/Brepro', '/LIBPATH:' + path.join(home[1], 'libs')], { cwd: build, env: compilerEnv });
if (process.argv.includes('--scale-only')) process.exit(0);
const hookSources = ['buffer.c', 'hook.c', 'trampoline.c', 'hde/hde64.c'].map(file => '../vendor/minhook/src/' + file);
compile(hookSources, [...includes, '/c']);
const hookObjects = hookSources.map(file => path.join('native', path.basename(file, '.c') + '.obj'));
// All of the runtime but its entry, which the tests include.
const runtimeSources = ['bundles', 'refresh', 'vm', 'journal', 'manifest', 'validation', 'window', 'input'].map(name => `../native/${name}.cpp`);
const identity = [...(version ? ['/DARK_VERSION=' + version] : []), ...(sourceCommit ? ['/DARK_COMMIT=' + sourceCommit.slice(0, 12)] : [])];
compile(['../native/runtime.cpp', ...runtimeSources], [...common, ...identity, '/LD', '/Fe../dist/loader/ArkRuntime.dll', ...hookObjects, '/link', '/Brepro']);
compile(['../native/manifest.cpp', '../native/validation.cpp', '../native/launcher.cpp'], [...common, '/Fe../dist/loader/ArkLoader.exe', '/link', '/Brepro']);
if (process.argv.includes('--test')) {
  compile(['../native/manifest.cpp', '../native/validation.cpp', '../tests/native_tests.cpp'], [...common, '/Fenative/NativeTests.exe', '/link', '/Brepro']);
  console.log(run(path.join(objects, 'NativeTests.exe'), [path.join(build, 'manifest-test-' + Date.now())]));
  compile(['../tests/runtime_tests.cpp', ...runtimeSources], [...common, '/Fenative/RuntimeTests.exe', ...hookObjects, '/link', '/Brepro']);
  console.log(run(path.join(objects, 'RuntimeTests.exe'), [path.join(build, 'runtime-test-' + Date.now())], { timeout: 60000 }));
  compile(['../native/window.cpp', '../tests/window_tests.cpp'], [...common, '/Fenative/WindowTests.exe', '/link', '/Brepro']);
  console.log(run(path.join(objects, 'WindowTests.exe'), [], { timeout: 30000 }));
  const game = path.join(build, 'window-stand-in'); fresh(game);
  compile(['../tests/window_engine.cpp'], [...common, '/LD', '/Fewindow-stand-in/UnityPlayer.dll', '/link', '/Brepro']);
  compile(['../tests/window_host.cpp'], [...common, '/Fewindow-stand-in/Arknights.exe', '/link', '/Brepro', 'window-stand-in/UnityPlayer.lib']);
  console.log(run(path.join(game, 'Arknights.exe'), [path.join(build, 'window-test-' + Date.now()), path.join(dist, 'loader/ArkRuntime.dll')], { timeout: 40000 }));
  compile(['../native/input.cpp', '../tests/input_tests.cpp'], [...common, '/Fenative/InputTests.exe', '/link', '/Brepro']);
  console.log(run(path.join(objects, 'InputTests.exe'), [], { timeout: 30000 }));
}
// The enlarger lies beside the worker. Building it takes a while and needs CMake, Ninja and vendor/ncnn.
if (!process.argv.includes('--no-upscaler')) require('./upscale.cjs').buildUpscaler();
const packages = process.env.QAQR_PY_PACKAGES || path.join(root, '.cache/packages');
if (!fs.existsSync(path.join(packages, 'PyInstaller'))) console.log(run(python, ['-m', 'pip', 'install', '--target', packages, '-r', 'python/requirements.txt']));
const tpk = path.join(root, 'vendor/UnityPy/UnityPy/resources/lzma.tpk');
if (fs.readFileSync(tpk).subarray(0, 42).toString().startsWith('version https://git-lfs.github.com/spec/')) run('git', [...bot, '-C', path.join(root, 'vendor/UnityPy'), 'lfs', 'pull']);
const staged = path.join(build, 'python'); fresh(staged);
fs.cpSync(path.join(root, 'vendor/UnityPy/UnityPy'), path.join(staged, 'UnityPy'), { recursive: true });
if (fs.readFileSync(path.join(staged, 'UnityPy/resources/lzma.tpk')).subarray(0, 42).toString().startsWith('version https://git-lfs.github.com/spec/')) throw Error('Fetch UnityPy Git LFS resources before building');
fs.copyFileSync(extension, path.join(staged, 'UnityPy/UnityPyBoost.pyd'));
const exportFile = path.join(staged, 'UnityPy/export/__init__.py');
if (/AudioClipConverter/.test(fs.readFileSync(exportFile, 'utf8'))) throw Error('Use the reviewed Mira-Tools/UnityPy fork with audio decoding excluded');
const workerEnv = { ...process.env, PYTHONPATH: [staged, packages].join(path.delimiter), PYINSTALLER_CONFIG_DIR: path.join(root, '.cache/pyinstaller') };
try { run(python, ['-c', 'import _brotli, lz4.block, PIL.Image, texture2ddecoder'], { env: workerEnv }); }
catch { throw Error('Python native dependencies do not match the build interpreter. Set QAQR_PYTHON to the interpreter used for QAQR_PY_PACKAGES, or install the pinned requirements for this interpreter.'); }
const excluded = [
  'fmod_toolkit', 'pyfmodex', 'UnityPy.export.AudioClipConverter', 'tkinter', 'numpy', 'pandas', 'openpyxl', 'lxml', 'scipy', 'matplotlib',
  // UnityPy opens paths with fsspec, which brings asyncio. The worker gives it bytes.
  'fsspec', 'asyncio',
  // Its Pillow drawing calls only fill masks.
  'PIL.AvifImagePlugin', 'PIL._avif', 'PIL._imagingft', 'PIL._imagingtk',
];
console.log(run(python, ['-m', 'PyInstaller', '--noconfirm', '--clean', '--onedir', '--name', 'ArknightsTools', '--distpath', dist, '--workpath', path.join(build, 'python-freeze'), '--specpath', build, '--paths', staged, '--paths', packages, '--collect-submodules', 'UnityPy', '--collect-data', 'UnityPy', '--collect-all', 'texture2ddecoder', '--collect-data', 'archspec', '--add-binary', path.join(objects, 'SpineScale.dll') + path.delimiter + '.', '--add-data', path.join(root, 'python/android_stock.bin') + path.delimiter + '.', '--add-data', path.join(root, 'python/vorbis_setups.bin') + path.delimiter + '.', ...excluded.flatMap(name => ['--exclude-module', name]), 'python/worker.py'], { env: workerEnv }));
if (process.env.GITHUB_ACTIONS !== 'true') {
  const workerSmoke = spawnSync(path.join(dist, 'ArknightsTools/ArknightsTools.exe'), [], { cwd: root, windowsHide: true, encoding: 'utf8', input: JSON.stringify({ action: 'self-check' }), timeout: 30000 });
  let smokeResponse;
  try { smokeResponse = JSON.parse(workerSmoke.stdout || ''); } catch { throw Error('The frozen offline worker did not start: ' + (workerSmoke.error?.message || workerSmoke.stderr || 'empty output')); }
  if (!smokeResponse.success || !smokeResponse.typetree || !smokeResponse.kernels) throw Error('The frozen offline worker lacks a compiled part: ' + JSON.stringify(smokeResponse));
}
const licenses = path.join(dist, 'licenses'); fs.mkdirSync(licenses, { recursive: true });
require('../cursor/build-qaqr.cjs').build({ output: path.join(dist, 'cursor'), test: process.argv.includes('--test') });
fs.copyFileSync(path.join(root, 'LICENSE'), path.join(licenses, 'Arknights-Mod-Tools-LICENSE.txt'));
fs.copyFileSync(path.join(root, 'vendor/minhook/LICENSE.txt'), path.join(licenses, 'MinHook-LICENSE.txt'));
fs.copyFileSync(path.join(root, 'vendor/UnityPy/LICENSE'), path.join(licenses, 'UnityPy-LICENSE.txt'));
fs.cpSync(path.join(root, 'licenses'), licenses, { recursive: true });
for (const dir of fs.readdirSync(packages).filter(name => name.endsWith('.dist-info') && !/fmod|pyfmod|unitypy/i.test(name))) {
  for (const name of fs.readdirSync(path.join(packages, dir)).filter(name => /licen[cs]e|copying/i.test(name))) fs.cpSync(path.join(packages, dir, name), path.join(licenses, dir, name), { recursive: true });
}
const inventory = {};
for (const entry of fs.readdirSync(dist, { recursive: true, withFileTypes: true })) if (entry.isFile()) {
  const file = path.join(entry.parentPath, entry.name), relative = path.relative(dist, file).split(path.sep).join('/');
  if (relative === 'component.json') continue;
  if (/fmod|M4ALauncher|Bootstrapper\.dll/i.test(relative)) throw Error('Opaque or unused audio binary in output: ' + relative);
  if (/\/PIL\/_(avif|imagingft|imagingtk)\./i.test(relative)) throw Error('Unused Pillow backend in output: ' + relative);
  inventory[relative] = hash(file);
}
const capabilities = [
  // Builds and the loader.
  'current-pc-bundle-rebuild', 'incremental-bundle-validation-v1', 'manifest-error-v1', 'incremental-bundle-build-v10', 'in-place-bundle-build-v1',
  'assetbundle-file-redirection', 'single-mod-reload-v2', 'multi-mod-reload-v1', 'binding-check-v1', 'partial-bindings-v1', 'matching-bundle-files-v1',
  'explicit-resources-v1', 'path-ids-v1', 'object-patches-v1', 'audio-build-v1', 'bundle-variants-v1', 'texture-hd-v1', 'texture-store-v1', 'enhance-v1',
  // The running game.
  'aspect-window-resize-v1', 'raw-mouse-coalesce-v1', 'runtime-status-v2', 'loaded-bundles-v1', 'launch-state-v1', 'runtime-cursor-v1', 'background-fps-v1', 'screen-refresh-v1',
  // Imports, previews and lists.
  'serve-all-v1', 'errors-v1', 'convert-v1', 'export-v1', 'skeleton-check-v1', 'content-preview-v1', 'preview-serve-v1', 'preview-operator-parts-v1',
  'preview-raw-models-v1', 'preview-blocks-v1', 'texture-rows-v1', 'model-settings-v1', 'resource-names-v1',
];
fs.writeFileSync(path.join(dist, 'component.json'), JSON.stringify({ schemaVersion: 1, protocol: 1, source: pins.repository, version, sourceCommit, sourceDirty, dependencies, buildStatus: 'compiled', gameRuntimeValidated: false, capabilities, files: inventory }, null, 2));
console.log('Built source-controlled loader and offline worker; no game executed.');
