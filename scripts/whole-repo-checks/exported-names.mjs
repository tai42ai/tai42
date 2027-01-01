// Prints, as JSON, the names each file given as an argument defines and exports: {"<file>": [{"name", "line"}]}.
// No definition, and left out: a default export, a name exported from another module, and one assigned the same name
// of a module imported whole, `export const a = ns.a` or `export type A = ns.A`.
import { readFileSync } from 'node:fs';
import ts from 'typescript';

function boundNames(name) {
  return ts.isIdentifier(name)
    ? [name]
    : name.elements.filter(ts.isBindingElement).flatMap((element) => boundNames(element.name));
}

function importedNames(source) {
  const names = new Set();
  for (const statement of source.statements) {
    if (!ts.isImportDeclaration(statement) || !statement.importClause) continue;
    const { name, namedBindings } = statement.importClause;
    if (name) names.add(name.text);
    if (namedBindings && ts.isNamespaceImport(namedBindings)) names.add(namedBindings.name.text);
    if (namedBindings && ts.isNamedImports(namedBindings)) {
      for (const element of namedBindings.elements) names.add(element.name.text);
    }
  }
  return names;
}

// The names `import * as ns` binds.
function importedNamespaces(source) {
  return source.statements.flatMap((statement) => {
    const bindings = ts.isImportDeclaration(statement) && statement.importClause?.namedBindings;
    return bindings && ts.isNamespaceImport(bindings) ? [bindings.name.text] : [];
  });
}

// Whether a declaration's whole value or type is its own name read from one of the namespaces.
function isReExport(name, value, namespaces) {
  return namespaces.some((namespace) => value?.getText() === `${namespace}.${name.getText()}`);
}

// `module.exports = { a, b: c }` exports a and b.
function commonJsExports(statement) {
  if (!ts.isExpressionStatement(statement) || !ts.isBinaryExpression(statement.expression)) return [];
  const { left, right } = statement.expression;
  if (left.getText() !== 'module.exports' || !ts.isObjectLiteralExpression(right)) return [];
  return right.properties.map((property) => property.name).filter(Boolean);
}

function exportedNames(source) {
  const imported = importedNames(source);
  const namespaces = importedNamespaces(source);
  return source.statements.flatMap((statement) => {
    if (ts.isExportDeclaration(statement)) {
      if (statement.moduleSpecifier || !statement.exportClause) return [];
      return statement.exportClause.elements
        .filter((element) => !imported.has((element.propertyName ?? element.name).text))
        .map((element) => element.name);
    }
    const flags = ts.canHaveModifiers(statement) ? ts.getCombinedModifierFlags(statement) : 0;
    if (!(flags & ts.ModifierFlags.Export)) return commonJsExports(statement);
    if (flags & ts.ModifierFlags.Default) return [];
    if (ts.isVariableStatement(statement)) {
      return statement.declarationList.declarations
        .filter(({ name, initializer }) => !isReExport(name, initializer, namespaces))
        .flatMap(({ name }) => boundNames(name));
    }
    if (ts.isTypeAliasDeclaration(statement) && isReExport(statement.name, statement.type, namespaces)) return [];
    return statement.name ? [statement.name] : [];
  });
}

const found = {};
for (const file of process.argv.slice(2)) {
  const source = ts.createSourceFile(file, readFileSync(file, 'utf8'), ts.ScriptTarget.Latest, true);
  if (source.parseDiagnostics.length > 0) {
    throw new Error(`${file}: ${ts.flattenDiagnosticMessageText(source.parseDiagnostics[0].messageText, '\n')}`);
  }
  found[file] = exportedNames(source).map((name) => ({
    name: name.text,
    line: source.getLineAndCharacterOfPosition(name.getStart()).line + 1,
  }));
}
console.log(JSON.stringify(found));
