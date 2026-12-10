#!/usr/bin/env node
/**
 * Validates every *.yaml in the given directory against the
 * HaPresetSchema shape contract. Used by .github/workflows/preset-validation.yml
 * to gate PRs that touch presets/.
 *
 * Mirrors HaPresetSchema in svitgrid services/api/src/models/schemas.ts,
 * which the cloud checks every preset against. Keep the two in lockstep: a
 * preset this accepts and the cloud rejects is silently left out of the
 * pairing list.
 */
const fs = require('fs');
const path = require('path');
const yaml = require('js-yaml');

// The protocols whose add-on reads Home Assistant entities: their preset must
// map at least one. The others are read by the add-on itself (EyBond collector,
// Modbus TCP), so their entityMap may be empty.
const RELAY_PROTOCOLS = ['home_assistant', 'home_assistant_solarman'];
const PROTOCOLS = [...RELAY_PROTOCOLS, 'home_assistant_eybond', 'home_assistant_modbus'];

function validate(preset, filename) {
  const errors = [];
  const required = ['id', 'version', 'brand', 'model', 'phases', 'hasBattery', 'protocolId', 'entityMap'];
  for (const field of required) {
    if (preset[field] === undefined) errors.push(`missing required field ${field}`);
  }
  if (preset.id !== undefined && !/^[a-z0-9-]+$/.test(preset.id)) {
    errors.push(`id ${JSON.stringify(preset.id)} must match /^[a-z0-9-]+$/`);
  }
  if (preset.version !== undefined && !/^\d+$/.test(String(preset.version))) {
    errors.push(`version must be a numeric string (got ${JSON.stringify(preset.version)})`);
  }
  if (preset.phases !== undefined && ![1, 2, 3].includes(preset.phases)) {
    errors.push(`phases must be 1, 2, or 3 (got ${preset.phases})`);
  }
  if (preset.entityMap !== undefined) {
    if (typeof preset.entityMap !== 'object' || Array.isArray(preset.entityMap)) {
      errors.push(`entityMap must be an object`);
    } else if (Object.keys(preset.entityMap).length === 0 &&
               RELAY_PROTOCOLS.includes(preset.protocolId)) {
      errors.push(`entityMap must have at least one entry`);
    }
  }
  if (preset.protocolId !== undefined && !PROTOCOLS.includes(preset.protocolId)) {
    errors.push(`protocolId must be one of ${PROTOCOLS.join(', ')}`);
  }
  for (const cmd of preset.commands || []) {
    if (!cmd.id) errors.push(`command missing id`);
    if (cmd.service && typeof cmd.service !== 'string') {
      errors.push(`command ${cmd.id} service must be string`);
    }
    if (cmd.service && !cmd.service.includes('.')) {
      errors.push(`command ${cmd.id} service must be 'domain.name' (got ${JSON.stringify(cmd.service)})`);
    }
    if (cmd.args && (typeof cmd.args !== 'object' || Array.isArray(cmd.args))) {
      errors.push(`command ${cmd.id} args must be an object`);
    }
  }
  if (errors.length > 0) {
    throw new Error(`${filename}:\n  ${errors.join('\n  ')}`);
  }
}

function main() {
  const dir = process.argv[2];
  if (!dir) {
    console.error('Usage: validate-presets.cjs <presets-dir>');
    process.exit(2);
  }
  const files = fs.readdirSync(dir).filter(f => f.endsWith('.yaml') || f.endsWith('.yml'));
  if (files.length === 0) {
    console.log(`No YAML files in ${dir} — nothing to validate.`);
    return;
  }
  let hadError = false;
  for (const file of files) {
    const fullPath = path.join(dir, file);
    try {
      const raw = fs.readFileSync(fullPath, 'utf8');
      const parsed = yaml.load(raw);
      validate(parsed, file);
      console.log(`✓ ${file}`);
    } catch (err) {
      console.error(`✗ ${err.message || err}`);
      hadError = true;
    }
  }
  if (hadError) process.exit(1);
}

main();
