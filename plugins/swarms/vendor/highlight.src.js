// Shiki with the console's themes, for the languages swarms write most.
// Rebuild: npm i shiki@3.23.0 && npx esbuild highlight.src.js --bundle --minify --format=esm --target=es2022 --outfile=highlight.js
import { createHighlighterCoreSync } from 'shiki/core';
import { createJavaScriptRegexEngine } from 'shiki/engine/javascript';
import css from 'shiki/langs/css.mjs';
import html from 'shiki/langs/html.mjs';
import json from 'shiki/langs/json.mjs';
import markdown from 'shiki/langs/markdown.mjs';
import python from 'shiki/langs/python.mjs';
import shell from 'shiki/langs/shellscript.mjs';
import sql from 'shiki/langs/sql.mjs';
import tsx from 'shiki/langs/tsx.mjs';
import xml from 'shiki/langs/xml.mjs';
import yaml from 'shiki/langs/yaml.mjs';
import dark from 'shiki/themes/github-dark.mjs';
import light from 'shiki/themes/github-light.mjs';

const shiki = createHighlighterCoreSync({
  themes: [dark, light], langs: [css, html, json, markdown, python, shell, sql, tsx, xml, yaml],
  engine: createJavaScriptRegexEngine({ forgiving: true }),
});
const LANGS = { css: 'css', html: 'html', htm: 'html', json: 'json', webmanifest: 'json', md: 'markdown', markdown: 'markdown', py: 'python', python: 'python',
  sh: 'shellscript', bash: 'shellscript', zsh: 'shellscript', shell: 'shellscript', sql: 'sql', js: 'tsx', mjs: 'tsx', cjs: 'tsx', jsx: 'tsx', ts: 'tsx', tsx: 'tsx',
  javascript: 'tsx', typescript: 'tsx', xml: 'xml', svg: 'xml', opml: 'xml', rss: 'xml', yaml: 'yaml', yml: 'yaml' };

/** Escaped HTML for one block, or null when the language is unknown. */
export function highlight(code, name) {
  const lang = Object.hasOwn(LANGS, name) ? LANGS[name] : null;
  return lang && shiki.codeToHtml(code, { lang, themes: { light: 'github-light', dark: 'github-dark' }, defaultColor: false, tokenizeMaxLineLength: 2000, tokenizeTimeLimit: 200 });
}
