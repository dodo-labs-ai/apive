/** The capability document of a server with the Memory module, used by tests of the shared workspace. */
export const CLOUD_CAPABILITY = {
  protocol: "apive",
  protocol_version: 1,
  edition: "cloud",
  api_base: "/api/v1",
  health_path: "/healthz",
  authentication: { required: true, scheme: "bearer" },
};

/** The capability document of an open-source server, which has no Memory. */
export const OSS_CAPABILITY = {
  ...CLOUD_CAPABILITY,
  edition: "oss",
  health_path: "/api/v1/health",
  authentication: { required: false, scheme: "none" },
};
