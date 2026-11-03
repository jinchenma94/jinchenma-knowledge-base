from kb_runtime import settings
cfg = settings().get('images', {})
print(cfg.get('mode', 'local'))
print(cfg.get('picgo_url', ''))
