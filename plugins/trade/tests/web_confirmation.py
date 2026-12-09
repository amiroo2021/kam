"""Exercise the same preview-then-confirm HTTP calls as the management UI."""

def confirm_management(client, path, *, json, headers):
    preview = client.post(path, json=json, headers=headers)
    if preview.status_code != 200:
        return preview
    assert preview.json()['status'] == 'PREVIEW'
    return client.post('/api/trade/execute', json={'preview_id': preview.json()['preview_id']}, headers=headers)
