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

// Read a simple property path without copying comments or accepting a call with side effects.
function memberPath(node) {
  while (ts.isParenthesizedExpression(node)) node = node.expression;
  if (ts.isIdentifier(node)) return node.text;
  if (!ts.isPropertyAccessExpression(node) || !ts.isIdentifier(node.name)) return;
  const base = memberPath(node.expression);
  if (base) return base + (node.questionDotToken ? '?.' : '.') + node.name.text;
}

// In { ...x, key: value } the explicit assignment wins. A later spread or
// unknown computed key can replace any earlier assignment in this object.
function effectiveAssignments(object) {
  const seen = new Set();
  const assignments = [];
  let uncertain = false;
  for (let i = object.properties.length - 1; i >= 0; --i) {
    const property = object.properties[i];
    const key = property.name;
    if (!key || !(ts.isIdentifier(key) || ts.isStringLiteral(key) || ts.isNumericLiteral(key))) {
      uncertain = true;
      continue;
    }
    if (seen.has(key.text)) continue;
    seen.add(key.text);
    if (!/^[A-Za-z_$][\w$]*$/.test(key.text) || key.text === '__proto__') continue;
    if (ts.isPropertyAssignment(property))
      assignments.push({name:key.text, value:property.initializer, node:property, uncertain});
    else if (ts.isShorthandPropertyAssignment(property))
      assignments.push({name:key.text, value:key, node:property, uncertain});
  }
  return assignments.reverse();
}

function returnScope(statement) {
  const guards = [];
  for (let child = statement, parent = statement.parent; parent; child = parent, parent = parent.parent) {
    if (ts.isFunctionLike(parent)) {
      const name = parent.name || (ts.isVariableDeclaration(parent.parent) && parent.parent.name);
      return {function: name && ts.isIdentifier(name) ? name.text : '', guards:guards.reverse()};
    }
    if (ts.isBlock(parent)) continue;
    // Don't infer the outcome of a switch, a loop or a finally handler.
    if (!ts.isIfStatement(parent) || guards.length >= 4) return;
    const expr = parent.expression.getText(sf);
    if (!expr || expr.length > 140 || /[\x00-\x1f\x7f]/.test(expr)) return;
    guards.push(child === parent.thenStatement ? expr : '!(' + expr + ')');
  }
}

function parseStartForReturn(statement) {
  // A source page can start inside the previous function. Its unmatched closing
  // braces do not invalidate a subsequent top-level function declaration.
  let top = statement;
  while (top.parent && top.parent !== sf) top = top.parent;
  return ts.isFunctionDeclaration(top) && top.name && top.body ? top.getStart(sf) : 0;
}

function returnFields() {
  const facts = [];
  const unresolved = new Set();
  let overflow = false;
  function readObject(object, path, scope, returnLine, uncertain = false) {
    if (path.length >= 8) { overflow = true; return; }
    const assignments = effectiveAssignments(object);
    const direct = Object.create(null);
    const directLines = Object.create(null);
    for (const entry of assignments) {
      const value = memberPath(entry.value);
      // Omit an oversized sibling map rather than selecting arbitrary siblings.
      if (!entry.uncertain && value && value.length <= 128) {
        const key = [...path, entry.name].join('.');
        direct[key] = value;
        directLines[key] = sf.getLineAndCharacterOfPosition(entry.node.getStart(sf)).line;
      }
    }
    const siblings = Object.keys(direct).length <= 16 ? direct : {};
    for (const entry of assignments) {
      const field = [...path, entry.name];
      const name = field.join('.');
      let expr = entry.value;
      while (ts.isParenthesizedExpression(expr)) expr = expr.expression;
      if (ts.isObjectLiteralExpression(expr)) {
        readObject(expr, field, scope, returnLine, uncertain || entry.uncertain);
      } else if (ts.isBinaryExpression(expr) && expr.operatorToken.kind === ts.SyntaxKind.QuestionQuestionToken) {
        const preferred = memberPath(expr.left), fallback = memberPath(expr.right);
        if (uncertain || entry.uncertain || !preferred || !fallback || Math.max(preferred.length, fallback.length, name.length) > 128) {
          if (name.length <= 128) unresolved.add(name);
          continue;
        }
        if (preferred === fallback) continue;
        if (facts.length >= 32) { overflow = true; return; }
        facts.push({...scope, field:name, preferred, fallback, direct:siblings,
                    direct_lines:siblings === direct ? directLines : {},
                    line:sf.getLineAndCharacterOfPosition(entry.node.getStart(sf)).line, return_line:returnLine});
      }
    }
  }
  function scan(node) {
    if (overflow) return;
    if (ts.isReturnStatement(node) && node.expression) {
      let expr = node.expression;
      while (ts.isParenthesizedExpression(expr)) expr = expr.expression;
      const scope = returnScope(node);
      // A clipped tail after a completed return is common in source receipts.
      // Reject parse errors through this return and an unterminated return at EOF.
      const endToken = node.getLastToken(sf);
      const start = input.operation === 'scoped_return_fields' ? parseStartForReturn(node) : 0;
      if (ts.isObjectLiteralExpression(expr) && endToken &&
          (node.end < sf.text.trimEnd().length || endToken.kind === ts.SyntaxKind.SemicolonToken) &&
          !sf.parseDiagnostics.some(d => d.start + (d.length || 0) >= start &&
            (d.start < node.end || (d.start === node.end && endToken.kind !== ts.SyntaxKind.SemicolonToken)))) {
        // Receipts sometimes begin at a return inside a function. If its
        // enclosing control flow is missing, identify candidates for follow-up
        // without asserting that this expression determines the function result.
        readObject(expr, [], scope, sf.getLineAndCharacterOfPosition(node.getStart(sf)).line, !scope);
      }
    }
    ts.forEachChild(node, scan);
  }
  scan(sf);
  if (overflow || unresolved.size > 32) return {status:'incomplete', facts:[], unresolved:[]};
  return {status:sf.parseDiagnostics.length ? 'incomplete' : 'parsed', facts, unresolved:[...unresolved]};
}

if (input.operation === 'return_fields' || input.operation === 'scoped_return_fields') {
  process.stdout.write(JSON.stringify(returnFields()));
} else {
  visit(sf);
  process.stdout.write(JSON.stringify(answer));
}
