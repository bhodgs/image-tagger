interface ImportMetaEnv {
  /** The playground's Amos server: the Modal proxy in modal/amos_medium.py. */
  readonly VITE_AMOS_BASE_URL?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
