import { runToolModeCheck } from './ingest.js';

export async function initializeToolMode(config, env = process.env, check = runToolModeCheck) {
  const mode = env.TEAM_AI_TOOL_MODE?.trim() || 'direct';
  delete env.TEAM_AI_PTC_CHECKED_MODEL;
  delete env.TEAM_AI_PTC_CHECKED_SDK;
  if (mode === 'direct') return { mode: 'direct', verified: false };
  if (mode !== 'ptc') throw new Error('PTC_UNSUPPORTED');
  let result;
  try { result = await check(config); } catch { throw new Error('PTC_UNVERIFIED'); }
  if (!result?.ok || result.mode !== 'ptc' || result.verified !== true
    || typeof result.model !== 'string' || !result.model || typeof result.sdk_version !== 'string' || !result.sdk_version) {
    throw new Error(result?.error_code === 'PTC_UNSUPPORTED' ? 'PTC_UNSUPPORTED' : 'PTC_UNVERIFIED');
  }
  if (typeof result.requested_model !== 'string' || result.model !== result.requested_model) throw new Error('PTC_UNVERIFIED');
  env.TEAM_AI_PTC_CHECKED_MODEL = result.model;
  env.TEAM_AI_PTC_CHECKED_SDK = result.sdk_version;
  return { mode: 'ptc', verified: true };
}
