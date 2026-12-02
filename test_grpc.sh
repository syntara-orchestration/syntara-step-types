#!/bin/bash
# Helper script to test the Python and Bash containers via grpcurl

set -e

PROTO_PATH=".venv/lib/python3.12/site-packages/syntara_plugin/contracts/proto"
PROTO_FILE="syntara_plugin/runtime/protocol/container.proto"
PYTHON_HOST="localhost:50051"
BASH_HOST="localhost:50052"
SERVICE="syntara.container.v1alpha1.ContainerService"
TLS_DIR="${TLS_DIR:-.runtime-grpc}"
# TLS_DIR needs client-ca.crt, client.crt, and client.key. The running image
# needs server.crt, server.key, and client-ca.crt mounted at its runtime path.
GRPC_TLS_ARGS=(
  -cacert "$TLS_DIR/client-ca.crt"
  -cert "$TLS_DIR/client.crt"
  -key "$TLS_DIR/client.key"
)

# Function to encode JSON to base64
encode_json() {
    echo -n "$1" | base64
}

# Test 1: Health Check
echo "Test 1: Health Check"
echo "===================="
grpcurl "${GRPC_TLS_ARGS[@]}" \
  -import-path "$PROTO_PATH" \
  -proto "$PROTO_FILE" \
  "$PYTHON_HOST" \
  "$SERVICE/Health"
grpcurl "${GRPC_TLS_ARGS[@]}" \
  -import-path "$PROTO_PATH" \
  -proto "$PROTO_FILE" \
  "$BASH_HOST" \
  "$SERVICE/Health"
echo ""

# Test 2: Python Print
echo "Test 2: Python Print"
echo "===================="
INPUTS=$(encode_json '{"code": "print(\"Hello from grpcurl!\")"}')
RUNTIME_CTX=$(encode_json '{}')

grpcurl "${GRPC_TLS_ARGS[@]}" \
  -import-path "$PROTO_PATH" \
  -proto "$PROTO_FILE" \
  -d "{
    \"start\": {
      \"invocation_id\": \"grpc-test-1\",
      \"step_revision_id\": \"syntara.script-python.script-python\",
      \"runtime_abi\": \"syntara.container/v1alpha2\",
      \"inputs_json\": \"$INPUTS\",
      \"runtime_context_json\": \"$RUNTIME_CTX\",
      \"timeout_seconds\": 60
    }
  }" \
  "$PYTHON_HOST" \
  "$SERVICE/Execute"
echo ""

# Test 3: Bash Echo
echo "Test 3: Bash Echo"
echo "================="
INPUTS=$(encode_json '{"code": "echo \"Hello from bash!\""}')

grpcurl "${GRPC_TLS_ARGS[@]}" \
  -import-path "$PROTO_PATH" \
  -proto "$PROTO_FILE" \
  -d "{
    \"start\": {
      \"invocation_id\": \"grpc-test-2\",
      \"step_revision_id\": \"syntara.script-bash.script-bash\",
      \"runtime_abi\": \"syntara.container/v1alpha2\",
      \"inputs_json\": \"$INPUTS\",
      \"runtime_context_json\": \"$RUNTIME_CTX\",
      \"timeout_seconds\": 60
    }
  }" \
  "$BASH_HOST" \
  "$SERVICE/Execute"
echo ""

# Test 4: Python with JSON output
echo "Test 4: Python JSON Output"
echo "=========================="
INPUTS=$(encode_json '{"code": "import json; print(json.dumps({\"status\": \"success\", \"value\": 42}))"}')

grpcurl "${GRPC_TLS_ARGS[@]}" \
  -import-path "$PROTO_PATH" \
  -proto "$PROTO_FILE" \
  -d "{
    \"start\": {
      \"invocation_id\": \"grpc-test-3\",
      \"step_revision_id\": \"syntara.script-python.script-python\",
      \"runtime_abi\": \"syntara.container/v1alpha2\",
      \"inputs_json\": \"$INPUTS\",
      \"runtime_context_json\": \"$RUNTIME_CTX\",
      \"timeout_seconds\": 60
    }
  }" \
  "$PYTHON_HOST" \
  "$SERVICE/Execute"

echo ""
echo "All tests completed!"
