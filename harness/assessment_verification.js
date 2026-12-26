// Parse the supplied excerpt only. No imports, resolution, evaluation or output generation from workspace code.
'use strict';
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const ts = require(input.typescript);
const sf = ts.createSourceFile(input.name, input.text, ts.ScriptTarget.Latest, true);
function literal(node) {
  if (!node) return undefined;
  if (ts.isStringLiteral(node) && node.text.length <= 96) return JSON.stringify(node.text);
  if (ts.isNumericLiteral(node) || [ts.SyntaxKind.TrueKeyword, ts.SyntaxKind.FalseKeyword, ts.SyntaxKind.NullKeyword].includes(node.kind))
    return node.getText(sf);
}
function enclosingRoute(node) {
  for (let fn = node; fn; fn = fn.parent) {
    if (!ts.isFunctionLike(fn)) continue;
    const call = fn.parent;
    if (!call || !ts.isCallExpression(call) || !ts.isPropertyAccessExpression(call.expression)) return;
    const method = call.expression.name.text;
    const url = call.arguments[0], param = fn.parameters[1]?.name;
    if (!/^(get|post|put|delete|patch|head|options)$/.test(method) || !url || !ts.isStringLiteral(url)
        || !/^\/[\w/.:~-]{0,150}$/.test(url.text) || !param || !ts.isIdentifier(param)) return;
    return {label: method.toUpperCase() + ' ' + url.text, receiver: param.text};
  }
}
function consequence(statement, route) {
  if (ts.isBlock(statement)) statement = statement.statements[0];
  if (!statement) return;
  const expr = statement.expression;
  if (ts.isReturnStatement(statement)) {
    const value = literal(expr);
    if (value !== undefined) return {effect: 'return', value};
    if (!route || !expr || !ts.isCallExpression(expr) || !ts.isPropertyAccessExpression(expr.expression)
        || expr.expression.name.text !== 'json') return;
    const status = expr.expression.expression;
    if (!ts.isCallExpression(status) || !ts.isPropertyAccessExpression(status.expression)
        || status.expression.name.text !== 'status' || status.expression.expression.getText(sf) !== route.receiver
        || status.arguments.length !== 1 || !ts.isNumericLiteral(status.arguments[0])
        || !/^[1-5]\d\d$/.test(status.arguments[0].text)) return;
    const out = {effect: 'http_status', value: status.arguments[0].text};
    const body = expr.arguments[0];
    if (body && ts.isObjectLiteralExpression(body) && body.properties.every(
      p => ts.isPropertyAssignment(p) && (ts.isIdentifier(p.name) || ts.isStringLiteral(p.name)))) {
      const fields = new Map(body.properties.map(p => [p.name.text, literal(p.initializer)]));
      for (const [key, val] of fields) if (val !== undefined) {
        out.field = key; out.field_value = val; break;
      }
    }
    return out;
  }
  if (ts.isThrowStatement(statement) && ts.isNewExpression(expr) && ts.isIdentifier(expr.expression)
      && expr.arguments?.length === 1 && ts.isStringLiteral(expr.arguments[0])) {
    const message = literal(expr.arguments[0]);
    if (message !== undefined) return {effect:'throw', value:expr.expression.text + '(' + message + ')'};
  }
}
let answer = null;
function visit(node) {
  if (answer) return;
  if (ts.isIfStatement(node)) {
    const expr = node.expression.getText(sf), route = enclosingRoute(node);
    const result = consequence(node.thenStatement, route);
    const start = node.getStart(sf), end = node.thenStatement.end;
    if (result && expr.length <= 140 && !/[\x00-\x1f\x7f]/.test(expr) &&
        !sf.parseDiagnostics.some(d => d.start >= start && d.start <= end)) {
      answer = {...result, condition:expr, line:sf.getLineAndCharacterOfPosition(start).line,
                site:route?.label || ''};
      return;
    }
  }
  ts.forEachChild(node, visit);
}
visit(sf);
process.stdout.write(JSON.stringify(answer));
