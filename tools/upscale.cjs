// Builds ArkUpscale (native/upscale) for Windows x64 into dist/upscale. Incremental: CMake and Ninja decide what is stale.
const fs = require('node:fs'), path = require('node:path');
const { spawnSync } = require('node:child_process');
const root = path.resolve(__dirname, '..'), source = path.join(root, 'native/upscale'), build = path.join(root, 'build/upscale'), out = path.join(root, 'dist/upscale');
const ncnn = process.env.ARK_NCNN_DIR || path.join(root, 'vendor/ncnn');
// ncnn stays at the commit this repository records (.gitmodules: update = none): its layers are part of the result.
// Of its own submodules only glslang is needed.
function sources() {
  if (fs.existsSync(path.join(ncnn, 'glslang/CMakeLists.txt'))) return;
  if (process.env.ARK_NCNN_DIR) throw Error('ARK_NCNN_DIR has no ncnn with its glslang submodule');
  run('git', ['submodule', 'update', '--init', '--checkout', '--depth', '1', '--', 'vendor/ncnn']);
  run('git', ['submodule', 'update', '--init', '--depth', '1', '--', 'glslang'], { cwd: ncnn });
}
function run(exe, args, options = {}) {
  const result = spawnSync(exe, args, { cwd: root, windowsHide: true, encoding: 'utf8', maxBuffer: 64 * 1024 * 1024, ...options });
  if (result.status !== 0) throw Error([result.error?.message, result.stdout, result.stderr].filter(Boolean).join('\n').slice(-8000) || exe + ' failed');
  return result.stdout.trim();
}
function compilerEnv() {
  const vswhere = path.join(process.env['ProgramFiles(x86)'] || 'C:/Program Files (x86)', 'Microsoft Visual Studio/Installer/vswhere.exe');
  const studio = run(vswhere, ['-latest', '-products', '*', '-requires', 'Microsoft.VisualStudio.Component.VC.Tools.x86.x64', '-property', 'installationPath']);
  if (!studio) throw Error('Visual C++ x64 build tools are required');
  const output = run('cmd.exe', ['/d', '/s', '/c', `""${path.join(studio, 'VC/Auxiliary/Build/vcvars64.bat')}" >nul && set"`], { windowsVerbatimArguments: true });
  const env = { ...process.env };
  for (const line of output.split(/\r?\n/)) { const offset = line.indexOf('='); if (offset > 0) env[line.slice(0, offset)] = line.slice(offset + 1); }
  return env;
}
function buildUpscaler() {
  sources();
  const configured = fs.existsSync(path.join(build, 'build.ninja'));
  // Setting up the compiler takes longer than an unchanged build.
  const current = configured && /no work to do/.test(spawnSync('ninja', ['-C', build, '-n'], { encoding: 'utf8', windowsHide: true }).stdout || '');
  const env = current ? process.env : compilerEnv();
  if (!configured)
    run('cmake', ['-S', source, '-B', build, '-G', 'Ninja', '-DCMAKE_BUILD_TYPE=Release', '-DCMAKE_C_COMPILER=cl', '-DCMAKE_CXX_COMPILER=cl', '-DNCNN_DIR=' + ncnn.replaceAll('\\', '/')], { env });
  if (!current) run('cmake', ['--build', build], { env });
  fs.mkdirSync(path.join(out, 'models'), { recursive: true });
  for (const file of ['ArkUpscale.dll', 'ArkUpscale.exe']) fs.copyFileSync(path.join(build, file), path.join(out, file));
  fs.cpSync(path.join(source, 'models'), path.join(out, 'models'), { recursive: true }); // with the licences of the networks
  fs.copyFileSync(path.join(ncnn, 'LICENSE.txt'), path.join(out, 'ncnn-LICENSE.txt'));
  fs.copyFileSync(path.join(ncnn, 'glslang/LICENSE.txt'), path.join(out, 'glslang-LICENSE.txt'));
  return out;
}
module.exports = { buildUpscaler };
if (require.main === module) {
  const started = Date.now();
  buildUpscaler();
  console.log(`Built ArkUpscale in ${((Date.now() - started) / 1000).toFixed(1)} s`);
}
