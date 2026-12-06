-- SHELVED, NOT APPLIED: Louis 2026-12-06 22:00Z "Don't treat it as exposed just clean the logs".
-- HUBLEAK1206 LL Hub token rotation (apply after v4 deploy). Values never leave the database.
create or replace function agent_hub.rotate_stage() returns jsonb
language plpgsql security definer set search_path to 'pg_catalog','extensions' as $$
declare u text; t text; nt text; base text; r extensions.http_response; sid uuid;
begin
  select decrypted_secret into u from vault.decrypted_secrets where name='agent_hub_url';
  select decrypted_secret into t from vault.decrypted_secrets where name='agent_hub_token';
  nt := rtrim(translate(encode(extensions.gen_random_bytes(32),'base64'),'+/','-_'),'=');
  base := regexp_replace(u, '/mcp/?$', '');
  select id into sid from vault.secrets where name='agent_hub_token_next';
  if sid is null then perform vault.create_secret(nt,'agent_hub_token_next','LL Hub staged token (HUBLEAK1206)');
  else perform vault.update_secret(sid, nt); end if;
  select id into sid from vault.secrets where name='agent_hub_mcp_url_next';
  if sid is null then perform vault.create_secret(base||'/t/'||nt||'/mcp','agent_hub_mcp_url_next','LL Hub URL-form for connectors, new token');
  else perform vault.update_secret(sid, base||'/t/'||nt||'/mcp'); end if;
  perform extensions.http_set_curlopt('CURLOPT_TIMEOUT_MS','15000');
  r := extensions.http(('POST', base||'/api/admin/token', array[extensions.http_header('Authorization','Bearer '||t)],
        'application/json', jsonb_build_object('action','stage','token',nt)::text)::extensions.http_request);
  return jsonb_build_object('http_status', r.status, 'body', left(r.content,300));
end $$;

create or replace function agent_hub.rotate_promote() returns jsonb
language plpgsql security definer set search_path to 'pg_catalog','extensions' as $$
declare u text; t text; nt text; base text; r extensions.http_response; sid uuid;
begin
  select decrypted_secret into u from vault.decrypted_secrets where name='agent_hub_url';
  select decrypted_secret into t from vault.decrypted_secrets where name='agent_hub_token';
  select decrypted_secret into nt from vault.decrypted_secrets where name='agent_hub_token_next';
  if nt is null then return jsonb_build_object('error','nothing staged'); end if;
  base := regexp_replace(u, '/mcp/?$', '');
  perform extensions.http_set_curlopt('CURLOPT_TIMEOUT_MS','15000');
  r := extensions.http(('POST', base||'/api/admin/token', array[extensions.http_header('Authorization','Bearer '||t)],
        'application/json', '{"action":"promote"}')::extensions.http_request);
  if r.status = 200 then
    select id into sid from vault.secrets where name='agent_hub_token';
    perform vault.update_secret(sid, nt);
  end if;
  return jsonb_build_object('http_status', r.status, 'body', left(r.content,300), 'vault_updated', r.status = 200);
end $$;

revoke all on function agent_hub.rotate_stage() from public, anon, authenticated;
revoke all on function agent_hub.rotate_promote() from public, anon, authenticated;
