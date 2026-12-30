export interface RunRecord {
  id: string;
  project_id: string;
  phase: string;
  budget_usd: number;
  spent_usd: number;
  data_policy: Record<string, boolean>;
  started_at: string;
  ended_at: string | null;
}

export interface ProjectSummary {
  id: string;
  name: string;
  stack_pack: string;
  run_count: number;
  latest_run_id: string | null;
  latest_phase: string | null;
}

export interface AgentRecord {
  id: string;
  run_id: string;
  role: string;
  domain: string | null;
  parent_agent_id: string | null;
  model_profile: string;
  status: string;
  graph_thread_id: string | null;
}

export interface TaskRecord {
  id: string;
  run_id: string;
  wave: number;
  domain: string;
  feature: string | null;
  kind: string;
  title: string;
  description: string;
  acceptance: unknown[];
  status: string;
  owner_agent_id: string | null;
  parent_task_id?: string | null;
  attempt: number;
  max_attempts: number;
  contract_reopens: number;
  base_sha?: string | null;
  branch: string | null;
  worktree_path?: string | null;
  graph_thread_id: string | null;
  pending_deps?: string[];
  budget_implement_usd?: number;
  budget_review_usd?: number;
  spent_implement_usd: number;
  spent_review_usd: number;
  version: number;
  created_at?: string;
  updated_at: string;
}

export interface WriteReservationRecord {
  id: number;
  run_id: string;
  task_id: string;
  path: string;
  expires_at: string;
  heartbeat_at: string;
  released_at: string | null;
}

export interface TaskDetailResponse {
  task: TaskRecord;
  write_set: string[];
  dependencies: string[];
  reservations: WriteReservationRecord[];
}

export interface DecisionRecord {
  id: string;
  run_id: string;
  idempotency_key: string;
  category: string;
  title: string;
  context: string;
  options: string[];
  recommendation: unknown;
  confidence: number | null;
  reversibility: string | null;
  impact: Record<string, unknown>;
  mode: string;
  status: string;
  answer: { action?: string; choice?: unknown; feedback?: string | null } | null;
  decided_by: string | null;
  graph_thread_id?: string | null;
  blocks_task_ids?: string[];
  version?: number;
  created_at: string;
  decided_at: string | null;
}

export interface ContractRecord {
  id: string;
  run_id: string;
  name: string;
  domain: string;
  kind: string;
  owner_agent_id?: string | null;
  current_version: number;
  status: string;
  breaking_in_wave: number;
  version?: number;
}

export interface ContractVersionRecord {
  contract_id: string;
  version: number;
  body: Record<string, unknown>;
  pinned_pointers: string[];
  change_kind: string;
  changed_elements: string[];
  change_summary: string | null;
  author_agent_id: string | null;
  approved_by: string | null;
  created_at: string;
}

export interface ContractVersionsResponse {
  contract_id: string;
  name: string;
  domain: string;
  kind: string;
  status: string;
  current_version: number;
  versions: ContractVersionRecord[];
}

export interface NoteRecord {
  id: string;
  run_id: string;
  task_id: string | null;
  feature: string | null;
  kind: "note" | "gotcha" | string;
  body: string;
  created_at: string;
}

export interface ModelCostBucket {
  key: string;
  calls: number;
  input_tokens: number;
  cached_tokens: number;
  output_tokens: number;
  cost_usd: number;
  est_value_usd: number;
}

export interface LlmCallRecord {
  id: number;
  run_id: string | null;
  agent_id: string | null;
  task_id: string | null;
  provider: string;
  model: string;
  profile: string;
  transport: string;
  billing_mode: string;
  input_tokens: number;
  cached_tokens: number;
  output_tokens: number;
  cost_usd: number;
  est_value_usd: number;
  latency_ms: number | null;
  replayed: boolean;
  created_at: string;
}

export interface CostsSummaryResponse {
  run_id: string;
  budget_usd: number;
  spent_usd: number;
  total_call_cost_usd: number;
  total_est_value_usd: number;
  call_count: number;
  cache_hit_rate: number;
  by_model: ModelCostBucket[];
  by_profile: ModelCostBucket[];
  calls?: LlmCallRecord[];
}

export interface FeatureMetricsSummary {
  name: string;
  status: string;
  budget_blackbox_tests_usd: number;
  spent_blackbox_tests_usd: number;
  dispute_rounds: number;
}

export interface MetricsSummaryResponse {
  run_id: string;
  phase: string;
  tasks_total: number;
  tasks_by_status: Record<string, number>;
  total_attempts: number;
  total_contract_reopens: number;
  active_reservations: number;
  contracts_count: number;
  pending_decisions: number;
  dispute_rounds_total: number;
  features: FeatureMetricsSummary[];
  events_count: number;
}

export interface ProviderConfig {
  transport: string;
  billing_mode: string;
  base_url: string | null;
  key_ref?: string | null;
  family: string | null;
  data_tier: string;
}

export interface ModelProfile {
  provider: string;
  model: string;
  family: string | null;
  price?: {
    in: number;
    cached_in?: number;
    out: number;
  };
  fallbacks?: string[];
}

export interface ModelsConfig {
  providers: Record<string, ProviderConfig>;
  profiles: Record<string, ModelProfile>;
  assignments: {
    roles: Record<string, string>;
    project_default: string;
    global_default: string;
  };
  policies?: {
    require_verifier_family_diversity?: boolean | string;
    upgrade_on_attempt?: number;
    benchmark_pin_models?: boolean;
    allow_openai_subscription_cli?: boolean;
  };
}

export type DecisionModeOption = "auto" | "approve" | "human";

export interface AutonomyOverrides {
  strategic: DecisionModeOption | null;
  tactical: DecisionModeOption | null;
  operational: DecisionModeOption | null;
  release_infra: DecisionModeOption | null;
}

export interface AutonomyConfig {
  preset: "autopilot" | "balanced" | "architect" | "full_control" | "benchmark";
  overrides: AutonomyOverrides;
  confidence_threshold: number;
  decision_timeout_minutes?: number | null;
}

export interface DataPolicyConfig {
  allow_free_tier: boolean;
  allow_trace_export: boolean;
}

export type SecretBackendKind = "keyring" | "encrypted_vault" | "cloud_encrypted";

export interface RuntimeSettingsResponse {
  server: { host: string; port: number };
  runtime: {
    max_heavy_exec_slots: number;
    max_concurrent_tasks: number;
    sandbox_limits: {
      memory: string;
      cpus: number;
      pids: number;
      node_max_old_space_mb: number;
    };
    sandbox_network: string;
    egress_proxy_allowlist: string[];
  };
  embeddings: {
    provider: string;
    model: string;
  };
  observability: {
    local_tracing: boolean;
    phoenix: boolean;
    langsmith_export: boolean;
  };
  budgets: {
    monthly_usd: number;
  };
  secrets_backends: SecretBackendKind[];
  sandbox_provider?: "modal" | "docker" | "replay_mock" | "unconfigured";
  modal_configured?: boolean;
  modal_app_name?: string | null;
  default_repo_path?: string | null;
  blackboard_backend?: "sqlite" | "postgres" | "json" | "memory";
}

export type PreviewEnv = "sandbox" | "local" | "staging" | "production";

export interface PreviewUrlResponse {
  run_id: string;
  env: PreviewEnv;
  url: string | null;
  available: boolean;
  provider?: string | null;
  sandbox_id?: string | null;
  port?: number | null;
  detail?: string | null;
}

export interface BlackboardEvent {
  id: number;
  publish_seq: number | null;
  run_id: string;
  type: string;
  subject_id: string | null;
  payload: Record<string, unknown>;
  created_at: string;
  published_at: string | null;
}

export interface MessageRecord {
  id: string;
  thread_id: string;
  from_id: string;
  to_id: string | null;
  body: string;
  created_at: string;
}

export interface ChatSessionSummary {
  run_id: string;
  title: string;
  project_id: string;
  phase: string;
  message_count: number;
  agent_count: number;
  is_chat_session: boolean;
  started_at: string;
  ended_at: string | null;
}

export type ExecutionMode = "auto" | "plan_only" | "sandbox";

export type RepoMode = "greenfield" | "existing_repo";

export interface ACPServerStatus {
  id: string;
  label: string;
  command: string[];
  family: string;
  description: string;
  install_hint: string;
  auth_note: string;
  supports_mcp: boolean;
  installed: boolean;
  binary_path: string | null;
  available_in_current_mode: boolean;
}

export interface ACPServersResponse {
  available_in_current_mode: boolean;
  servers: ACPServerStatus[];
}

export interface ACPProbeResponse {
  agent_id: string;
  ok: boolean;
  server_name: string | null;
  server_version: string | null;
  protocol_version: number | null;
  error: string | null;
}

export interface RepoInspectResponse {
  path: string;
  name: string;
  is_git_repo: boolean;
  current_branch: string | null;
  head_sha: string | null;
  is_dirty: boolean;
  detected_stacks: string[];
  openapi_paths: string[];
  file_count: number;
  warnings: string[];
}

export interface ChatRunCreatedResponse {
  run: RunRecord;
  chat: ChatSessionSummary;
  messages: MessageRecord[];
  agents: AgentRecord[];
  orchestration_started?: boolean;
}

export type AgentLayer = 1 | 2 | 3;

export type AgentRole =
  | "orchestrator"
  | "lead"
  | "implementer"
  | "test_writer"
  | "reviewer"
  | "integration"
  | "release";

export type AgentAuthSource =
  | "profile_default"
  | "api_key"
  | "openai_subscription"
  | "acp_agent";

export interface AgentSlotConfig {
  id: string;
  name: string;
  layer: AgentLayer;
  role: AgentRole;
  domain: string | null;
  parent_id: string | null;
  model_profile: string;
  auth_source: AgentAuthSource;
  api_key_var: string | null;
  acp_agent_id?: string | null;
  model_name: string | null;
  enabled: boolean;
}

export interface AgentRosterConfig {
  agents: AgentSlotConfig[];
}

export interface ApiKeyPublicRecord {
  name: string;
  provider: string;
  provider_label: string;
  key_ref: string;
  masked_preview: string;
  backend: SecretBackendKind;
  assigned_agents: string[];
  created_at: string;
}

export interface ApiKeysStatusResponse {
  backend: SecretBackendKind;
  vault_unlocked: boolean;
  vault_exists: boolean;
  keys: ApiKeyPublicRecord[];
}

export interface ProviderCatalogEntry {
  id: string;
  label: string;
  default_provider_id: string;
  transport: string;
  billing_mode: string;
  family: string;
  default_base_url: string | null;
  supports_tool_calling: boolean;
  requires_api_key: boolean;
  allow_custom_model: boolean;
  models: string[];
}

export interface ProviderCatalogResponse {
  providers: ProviderCatalogEntry[];
}

export interface KeyModelsResponse {
  key_name: string;
  provider: string;
  provider_label: string;
  models: string[];
  source: "live_api" | "catalog_fallback";
  detail: string | null;
}

export interface ModelProfileUpsertPayload {
  profile_name: string;
  auth_source: "provider_default" | "api_key" | "openai_subscription";
  api_key_var?: string | null;
  provider?: string | null;
  model: string;
  input_per_m?: number;
  cached_input_per_m?: number;
  output_per_m?: number;
  fallbacks?: string[];
}

export interface OpenAISubscriptionStatus {
  enabled: boolean;
  available_in_current_mode?: boolean;
  cli_installed: boolean;
  cli_path: string | null;
  cli_version: string | null;
  models: string[];
  supports_tool_calling: boolean;
  policy_note: string;
  setup_hint: string;
}

export interface TestConnectionResponse {
  ok: boolean;
  provider: string;
  model: string;
  transport: string;
  latency_ms: number;
  reply_preview: string;
  error: string | null;
}

export interface PurgeTestRunsResponse {
  deleted_count: number;
  deleted_run_ids: string[];
}

export interface AuthConfigResponse {
  auth_mode: "local" | "clerk";
  cloud_mode: boolean;
}

export interface AuthUserRecord {
  user_id: string;
  email: string | null;
  name: string | null;
  auth_mode: "local" | "clerk";
}

export interface WorkspaceFileEntry {
  path: string;
  size: number;
  sha256: string;
  language: string;
  is_binary: boolean;
}

export interface WorkspaceFilesResponse {
  run_id: string;
  source: "live" | "snapshot" | "empty";
  head_sha: string | null;
  base_sha: string | null;
  file_count: number;
  total_bytes: number;
  updated_at: string | null;
  files: WorkspaceFileEntry[];
}

export interface WorkspaceFileContentResponse {
  run_id: string;
  path: string;
  size: number;
  language: string;
  is_binary: boolean;
  truncated: boolean;
  content: string;
}

export interface WorkspaceFileDiff {
  path: string;
  status: "added" | "modified" | "deleted";
  additions: number;
  deletions: number;
  patch: string;
}

export interface WorkspaceDiffResponse {
  run_id: string;
  base_sha: string | null;
  head_sha: string | null;
  files: WorkspaceFileDiff[];
}

export interface GitHubExportRequest {
  owner: string;
  repo: string;
  branch?: string;
  commit_message?: string;
  create_repo?: boolean;
  private?: boolean;
  github_token?: string | null;
  token_key_var?: string | null;
}

export interface GitHubExportResponse {
  run_id: string;
  repo_url: string;
  branch: string;
  commit_sha: string;
  files_pushed: number;
}
