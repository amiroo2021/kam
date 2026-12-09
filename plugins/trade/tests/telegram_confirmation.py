"""Press a real displayed button, not an invented generic confirm callback."""
from plugins.trade.confirmation import confirmation_fingerprint


def displayed_confirm(screen):
    return next(b['callback_data'].removeprefix('trade:') for row in screen.buttons for b in row
                if b['callback_data'].removeprefix('trade:').startswith(('confirm:', 'resume_confirm:')))


def business_fields(req):
    assert req['confirmed'] is True and req['desk'] == 'perp' and req['operation_id']
    assert req['confirmation_fingerprint'] == confirmation_fingerprint(req)
    if req['operation'] == 'ladder':
        assert req['execution_id']
    return {k:v for k,v in req.items() if k not in {
        'confirmed','desk','operation_id','confirmation_fingerprint','execution_id'}}
