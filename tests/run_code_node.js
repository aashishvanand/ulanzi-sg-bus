// Runs one n8n Code node's JavaScript with minimal stand-ins for $json, $(...) and
// $getWorkflowStaticData. Reads {code, json, config, state} as JSON on stdin and prints
// {result, state} (or {error}).
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const state = input.state || {};
const $ = () => ({ first: () => ({ json: input.config || {} }), item: { json: input.config || {} } });
const $getWorkflowStaticData = () => state;
try {
  const fn = new Function('$json', '$', '$getWorkflowStaticData', input.code);
  const result = fn(input.json, $, $getWorkflowStaticData);
  console.log(JSON.stringify({ result, state }));
} catch (e) {
  console.log(JSON.stringify({ error: String(e.message || e), state }));
}
