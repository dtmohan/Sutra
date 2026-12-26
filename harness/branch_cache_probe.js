// Fixed paired-function fixture. Workspace code outside the pinned declarations never executes.
'use strict';
const fs = require('node:fs');
const path = require('node:path').posix;
const crypto = require('node:crypto');
const vm = require('node:vm');
const packet = JSON.parse(fs.readFileSync(0, 'utf8'));
const ts = require(packet.typescript);
const names = ['computeChart', 'kpBase'];
const bodies = Object.create(null);
for (const [index, file] of packet.paths.entries()) {
  const name = names[index];
  const tree = ts.createSourceFile(file, packet.sources[file], ts.ScriptTarget.Latest, true);
  const declarations = tree.statements.filter(node => ts.isFunctionDeclaration(node) && node.name?.text === name);
  if (declarations.length !== 1) throw new Error('Ambiguous declaration');
  if (index === 0) {
    const imports = tree.statements.filter(node => ts.isImportDeclaration(node) &&
      !node.importClause?.isTypeOnly && ts.isNamedImports(node.importClause?.namedBindings ?? tree) &&
      node.importClause.namedBindings.elements.some(element => !element.isTypeOnly && element.name.text === 'kpBase' &&
        (!element.propertyName || element.propertyName.text === 'kpBase')));
    if (imports.length !== 1 || !imports[0].moduleSpecifier.text.startsWith('.')) throw new Error('Unbound callee');
    const target = path.normalize(path.join(path.dirname(file), imports[0].moduleSpecifier.text));
    if (![target, target + '.ts', target + '.tsx', target.replace(/\.js$/, '.ts')].includes(packet.paths[1])) {
      throw new Error('Different imported file');
    }
  }
  const original = declarations[0].getText(tree);
  const hash = crypto.createHash('sha256').update(original).digest('hex');
  if (hash !== packet.declarations[name]) throw new Error('Unsupported declaration version');
  const compiled = ts.transpileModule('(' + original.replace(/^export\s+/, '') + ')',
    { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText;
  bodies[name] = deps => vm.runInNewContext(compiled, deps, { filename: file, timeout: 250 });
}

function observe(mode) {
  const calls = Object.create(null);
  function spy(name, fn) {
    calls[name] = 0;
    return (...args) => { calls[name]++; return fn(...args); };
  }
  const freshStability = {}, freshNow = {}, cachedNow = {}, cachedStability = {}, cachedCusps = {}, reading = {};
  const cachedKP = { cusps: cachedCusps, now: cachedNow };
  if (mode === 'present') cachedKP.stability = cachedStability;
  if (mode === 'null') cachedKP.stability = null;
  const chart = { latitude: 10, longitude: 11 };
  const utc = { toISO: spy('utc.toISO', () => '2000-01-01T00:00:00Z') };
  const callee = bodies.kpBase({
    positionsAt: spy('kpBase.positionsAt', () => []), setMode: spy('kpBase.setMode', () => undefined),
    C: { SEFLG_SIDEREAL: 1 },
    sweph: { houses_ex: spy('kpBase.sweph.houses_ex', () => ({ flag: 0, data: { houses: Array(12).fill(0) } })) },
    norm360: spy('kpBase.norm360', x => x), ayanamsaAt: spy('kpBase.ayanamsaAt', () => 24),
    kpStability: spy('kpBase.kpStability', () => freshStability), judgementNow: spy('kpBase.judgementNow', () => freshNow)
  });
  const compute = bodies.computeChart({
    resultCacheKey: spy('computeChart.resultCacheKey', () => 'key'),
    resultCacheGet: spy('computeChart.resultCacheGet', () => ({ reading, kp: cachedKP })),
    birthInstant: spy('computeChart.birthInstant', () => ({ utc, basis: { displayZone: 'UTC' } })),
    julianDay: spy('computeChart.julianDay', () => 2451545),
    opts0: spy('computeChart.opts0', () => ({ nodeType: 'mean' })), kpBase: spy('computeChart.kpBase', callee),
    evaluate: spy('computeChart.evaluate', () => ({}))
  });
  const result = compute(chart);
  const origin = (value, alternatives) => Object.entries(alternatives).find(([, marker]) => value === marker)?.[0] || 'other';
  return { cached_stability: mode, calls, returned: {
    stability: origin(result.kp.stability, { cached: cachedStability, fresh: freshStability }),
    now: origin(result.kp.now, { cached: cachedNow, fresh: freshNow }), chart: origin(result.chart, { request: chart }),
    cusps: origin(result.kp.cusps, { cached: cachedCusps }), reading: origin(result.reading, { cached: reading })
  } };
}
process.stdout.write(JSON.stringify(['present', 'missing', 'null'].map(observe)));
