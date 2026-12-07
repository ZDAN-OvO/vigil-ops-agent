CREATE TABLE kb.documents (
    tenant_id text NOT NULL,
    id text NOT NULL,
    acl_roles text[] NOT NULL CHECK (cardinality(acl_roles) > 0),
    environment text NOT NULL,
    knowledge_type text NOT NULL CHECK (knowledge_type IN (
        'business_knowledge', 'operation_constraint', 'runbook', 'incident_postmortem'
    )),
    service text,
    owner text,
    current_version_id uuid,
    deleted_at timestamptz,
    PRIMARY KEY (tenant_id, id),
    CHECK (deleted_at IS NULL OR current_version_id IS NULL)
);

CREATE TABLE kb.document_versions (
    id uuid PRIMARY KEY,
    tenant_id text NOT NULL,
    document_id text NOT NULL,
    source text NOT NULL,
    review_status text NOT NULL DEFAULT 'draft' CHECK (review_status IN ('draft', 'approved')),
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    published_at timestamptz,
    effective_from timestamptz,
    effective_to timestamptz,
    parser_version text NOT NULL,
    raw_sha256 text NOT NULL CHECK (raw_sha256 ~ '^[0-9a-f]{64}$'),
    normalized_sha256 text NOT NULL CHECK (normalized_sha256 ~ '^[0-9a-f]{64}$'),
    UNIQUE (tenant_id, document_id, id),
    FOREIGN KEY (tenant_id, document_id) REFERENCES kb.documents (tenant_id, id),
    CHECK (effective_from IS NULL OR effective_to IS NULL OR effective_from < effective_to),
    CHECK (published_at IS NULL OR review_status = 'approved')
);

ALTER TABLE kb.documents ADD CONSTRAINT current_version_of_document
    FOREIGN KEY (tenant_id, id, current_version_id)
    REFERENCES kb.document_versions (tenant_id, document_id, id);

CREATE TABLE kb.blocks (
    version_id uuid NOT NULL REFERENCES kb.document_versions (id),
    ordinal integer NOT NULL CHECK (ordinal >= 0),
    kind text NOT NULL CHECK (kind IN ('heading', 'text', 'table', 'code')),
    content text NOT NULL,
    section text[] NOT NULL,
    page integer CHECK (page >= 1),
    line_start integer CHECK (line_start >= 1),
    line_end integer CHECK (line_end >= line_start),
    PRIMARY KEY (version_id, ordinal)
);

CREATE TABLE kb.chunks (
    id uuid PRIMARY KEY,
    version_id uuid NOT NULL REFERENCES kb.document_versions (id),
    ordinal integer NOT NULL CHECK (ordinal >= 0),
    content text NOT NULL,
    search_text text NOT NULL,
    section_or_page text NOT NULL,
    chunker_version text NOT NULL,
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    UNIQUE (version_id, ordinal),
    UNIQUE (version_id, id)
);

CREATE TABLE kb.chunk_blocks (
    version_id uuid NOT NULL,
    chunk_id uuid NOT NULL,
    block_ordinal integer NOT NULL,
    PRIMARY KEY (chunk_id, block_ordinal),
    FOREIGN KEY (version_id, chunk_id) REFERENCES kb.chunks (version_id, id),
    FOREIGN KEY (version_id, block_ordinal) REFERENCES kb.blocks (version_id, ordinal)
);

CREATE TABLE kb.embedding_sets (
    id uuid PRIMARY KEY,
    model text NOT NULL,
    dim integer NOT NULL CHECK (dim BETWEEN 1 AND 16000),
    preprocess_version text NOT NULL,
    provider text NOT NULL,
    distance text NOT NULL DEFAULT 'cosine' CHECK (distance = 'cosine'),
    status text NOT NULL CHECK (status IN ('active', 'backfilling', 'retired')),
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    UNIQUE (id, dim)
);

CREATE UNIQUE INDEX one_active_set ON kb.embedding_sets (status) WHERE status = 'active';

CREATE TABLE kb.embedding_state (
    singleton boolean PRIMARY KEY CHECK (singleton),
    active_set_id uuid REFERENCES kb.embedding_sets (id)
);

INSERT INTO kb.embedding_state (singleton) VALUES (true);

CREATE TABLE kb.chunk_embeddings (
    set_id uuid NOT NULL,
    chunk_id uuid NOT NULL REFERENCES kb.chunks (id),
    dim integer NOT NULL,
    embedding vector NOT NULL CHECK (vector_dims(embedding) = dim),
    PRIMARY KEY (set_id, chunk_id),
    FOREIGN KEY (set_id, dim) REFERENCES kb.embedding_sets (id, dim)
);
