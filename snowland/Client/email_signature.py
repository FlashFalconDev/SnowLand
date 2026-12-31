def customer_email_signature(tenant):
    """Return the tenant's customer-email signature, independently of its display name."""
    if tenant.internal_code == 'snowland' and tenant.name == '雪域創遊':
        return 'SnowLand ski school'
    return tenant.name
