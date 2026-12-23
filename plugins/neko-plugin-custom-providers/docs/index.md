# Configure a provider

Paste a JSON array into the plugin's draft field, save and choose **导入草稿**. Import replaces the instance list; removing an instance also removes its bound vault credentials. Use **刷新模型** before selecting the provider for chat or a subtask.

```json
[{"id":"my-gateway","display_name":"My gateway","protocol":"openai-chat","base_url":"https://api.example.com/v1","auth":{"type":"api_key","secret_name":"provider_my-gateway_api_key"},"model_discovery":{"mode":"static_list","static_models":["example-model"]}}]
```

Enter the credential reference in `credential_name` and the value **only** in the masked `credential_value` field. Import copies it into the scoped vault. Clear the temporary credential field after import. Never enter keys in tool arguments, URLs, static headers, or JSON drafts. `custom_headers` is for public metadata; use `custom_header_secrets` to map sensitive header names to vault references. Use `auth.type: none` for an unauthenticated endpoint.

Choose `openai-chat`, `openai-responses`, `anthropic-messages`, or `codex-cli-profile`. The latter requires an installed Codex CLI; supported wire APIs depend on the CLI version. Neko manages a separate profile home. To fetch models, use `{"mode":"models_endpoint","endpoint_path":"/models"}`. For a local catalog use `mode: catalog_file` with `catalog_file` set to an absolute regular JSON file. Only trusted loopback services may use HTTP; other endpoints require HTTPS. Disabling the plugin removes its routes without deleting saved configuration.

For a single model without a JSON draft, fill in the quick-add ID, URL, protocol and model fields, then import. The wizard preserves other instances. A named API credential is optional.
