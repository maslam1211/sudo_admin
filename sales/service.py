"""Rules for leads, calls and sales (views stay thin)."""
from __future__ import annotations

import datetime as dt
import re

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from .models import CallLog, Lead, SoldTag, TagSale

# Not picked: try again after these delays (by attempt number); later attempts use the last one.
RETRY_DELAYS = [dt.timedelta(hours=2), dt.timedelta(hours=24), dt.timedelta(hours=48)]
MAX_ATTEMPTS_BEFORE_FLAG = 3   # shown as "tried 3×" so the team can give up or change the number


class SalesError(ValueError):
    pass


def clean_phone(raw) -> str:
    digits = re.sub(r'\D', '', str(raw or ''))
    if digits.startswith('91') and len(digits) == 12:
        digits = digits[2:]
    if digits.startswith('0') and len(digits) == 11:
        digits = digits[1:]
    if len(digits) != 10 or digits[0] not in '6789':
        raise SalesError('Enter a valid 10-digit Indian mobile number.')
    return digits


def _text(raw, limit, label, required=False) -> str:
    s = str(raw or '').strip()
    if required and not s:
        raise SalesError(f'{label} is required.')
    return s[:limit]


def parse_when(raw):
    """'2026-12-30T10:30' (datetime-local, India time) -> aware datetime, or None."""
    s = str(raw or '').strip()
    if not s:
        return None
    try:
        naive = dt.datetime.fromisoformat(s)
    except ValueError:
        raise SalesError('Enter a valid follow-up date and time.')
    return timezone.make_aware(naive, timezone.get_current_timezone()) if timezone.is_naive(naive) else naive


def create_lead(data, actor: str) -> Lead:
    phone = clean_phone(data.get('phone'))
    if Lead.objects.filter(phone=phone).exists():
        raise SalesError('A lead with this number already exists.')
    return Lead.objects.create(
        name=_text(data.get('name'), 200, 'Name', required=True), phone=phone,
        city=_text(data.get('city'), 100, 'City'), source=_text(data.get('source'), 60, 'Source'),
        notes=_text(data.get('notes'), 2000, 'Notes'),
        assigned_to=_text(data.get('assigned_to'), 200, 'Assigned to') or actor, created_by=actor,
    )


def update_lead(lead: Lead, data) -> Lead:
    phone = clean_phone(data.get('phone'))
    if Lead.objects.filter(phone=phone).exclude(pk=lead.pk).exists():
        raise SalesError('Another lead already has this number.')
    lead.name = _text(data.get('name'), 200, 'Name', required=True)
    lead.phone = phone
    lead.city = _text(data.get('city'), 100, 'City')
    lead.source = _text(data.get('source'), 60, 'Source')
    lead.notes = _text(data.get('notes'), 2000, 'Notes')
    lead.assigned_to = _text(data.get('assigned_to'), 200, 'Assigned to')
    lead.save()
    return lead


@transaction.atomic
def log_call(lead: Lead, data, actor: str, now=None) -> CallLog:
    """Record a call and move the lead on: status, retry time and attempt count."""
    now = now or timezone.now()
    outcome = data.get('outcome')
    if outcome not in dict(CallLog.OUTCOMES):
        raise SalesError('Choose what happened on the call.')
    follow_up = parse_when(data.get('next_follow_up'))
    if follow_up and follow_up <= now:
        raise SalesError('The follow-up time must be in the future.')
    if outcome == CallLog.PICKED_CALLBACK and not follow_up:
        raise SalesError('Set when to call back.')

    call = CallLog.objects.create(lead=lead, outcome=outcome, called_by=actor,
                                  notes=_text(data.get('notes'), 2000, 'Notes'))
    lead.last_called_at = now
    if outcome in CallLog.UNANSWERED:
        lead.attempts += 1
        lead.status = Lead.NOT_REACHABLE
        delay = RETRY_DELAYS[min(lead.attempts, len(RETRY_DELAYS)) - 1]
        lead.next_follow_up = follow_up or now + delay
    else:
        lead.attempts = 0
        lead.next_follow_up = follow_up
        if outcome == CallLog.PICKED_INTERESTED:
            lead.status = Lead.INTERESTED
        elif outcome == CallLog.PICKED_QUOTED:
            lead.status = Lead.QUOTED
        elif outcome == CallLog.PICKED_CALLBACK:
            lead.status = Lead.FOLLOW_UP
        elif outcome == CallLog.PICKED_DECLINED:
            lead.status, lead.next_follow_up = Lead.NOT_INTERESTED, None
        else:  # wrong number
            lead.status, lead.next_follow_up = Lead.INVALID, None
    lead.save()
    return call


QR_ID_RE = re.compile(r'^[A-Za-z0-9_-]{4,64}$')


def parse_tag_ids(raw) -> list[str]:
    """Split pasted or typed IDs on spaces, commas, semicolons and new lines; drop repeats."""
    seen, out = set(), []
    for token in re.split(r'[\s,;]+', str(raw or '')):
        if token and token not in seen:
            seen.add(token)
            out.append(token)
    return out


def _whole(data, key, label, lo, hi) -> int:
    raw = str(data.get(key) if data.get(key) not in (None, '') else 0).strip()
    try:
        n = int(raw)
    except ValueError:
        raise SalesError(f'{label} must be a whole number.')
    if not lo <= n <= hi:
        raise SalesError(f'{label} must be between {lo} and {hi}.')
    return n


@transaction.atomic
def record_sale(data, actor: str, lead: Lead | None = None) -> TagSale:
    if lead is None and data.get('lead_id'):
        lead = Lead.objects.filter(pk=data.get('lead_id')).first()
        if lead is None:
            raise SalesError('That lead no longer exists.')
    is_bulk = data.get('order_type') == 'bulk'
    name = _text(data.get('buyer_name'), 200, 'Buyer name') or (lead.name if lead else '')
    organisation = _text(data.get('organisation'), 200, 'Organisation') if is_bulk else ''
    if not name:
        raise SalesError('Buyer name is required.')
    phone = clean_phone(data.get('buyer_phone')) if str(data.get('buyer_phone') or '').strip() else (lead.phone if lead else '')

    if is_bulk:
        dark = _whole(data, 'dark_qty', 'Dark tags', 0, 100000)
        light = _whole(data, 'light_qty', 'Light tags', 0, 100000)
    else:
        style = data.get('tag_style') or TagSale.LIGHT
        if style not in dict(TagSale.STYLES):
            raise SalesError('Choose dark or light tags.')
        qty = _whole(data, 'quantity', 'Quantity', 0, 100000)
        dark, light = (qty, 0) if style == TagSale.DARK else (0, qty)
    qty = dark + light
    if qty < 1:
        raise SalesError('Enter how many tags were sold.')
    price_raw = data.get('unit_price')
    price = TagSale.DEFAULT_PRICE if price_raw in (None, '') else _whole(data, 'unit_price', 'Price per tag', 0, 1_000_000)
    shipping = _whole(data, 'shipping_charge', 'Shipping charge', 0, 1_000_000)

    mode = data.get('payment_mode') or TagSale.CASH
    if mode not in dict(TagSale.PAYMENTS):
        raise SalesError('Choose a payment mode.')
    try:
        sold_on = dt.date.fromisoformat(str(data.get('sold_on') or '')) if data.get('sold_on') else timezone.localdate()
    except ValueError:
        raise SalesError('Enter a valid sale date.')
    if sold_on > timezone.localdate():
        raise SalesError('The sale date cannot be in the future.')

    ids = parse_tag_ids(data.get('tag_ids'))
    bad = [i for i in ids if not QR_ID_RE.match(i)]
    if bad:
        raise SalesError(f'Not a valid tag ID: {bad[0][:30]}')
    if len(ids) > qty:
        raise SalesError(f'{len(ids)} tag IDs entered but only {qty} tag(s) sold.')
    taken = list(SoldTag.objects.filter(qr_id__in=ids).values_list('qr_id', flat=True))
    if taken:
        raise SalesError(f'Already sold: {", ".join(taken[:5])}.')

    sale = TagSale.objects.create(
        lead=lead, buyer_name=name, buyer_phone=phone, is_bulk=is_bulk, organisation=organisation,
        dark_qty=dark, light_qty=light, quantity=qty, unit_price=price, shipping_charge=shipping,
        total=qty * price + shipping, payment_mode=mode, sold_on=sold_on,
        notes=_text(data.get('notes'), 2000, 'Notes'), recorded_by=actor,
    )
    SoldTag.objects.bulk_create([SoldTag(sale=sale, qr_id=i) for i in ids])
    if lead:
        if lead.status != Lead.ACTIVATED:
            lead.status = Lead.WON
        lead.next_follow_up, lead.attempts = None, 0
        lead.save()
    return sale


def mark_activated(lead: Lead) -> Lead:
    """Last pipeline stage: the buyer has activated the tag. Only an ordered lead can be activated."""
    if lead.status not in (Lead.WON, Lead.ACTIVATED):
        raise SalesError('Record the order before marking the tag as activated.')
    lead.status = Lead.ACTIVATED
    lead.save()
    return lead


def pipeline_report(days: int | None = None, now=None) -> dict:
    """Funnel and per-source results for leads created in the last ``days`` days (all time if None).

    A lead counts for every stage it has reached, so a lead that was quoted and later said no
    still counts as quoted.
    """
    now = now or timezone.now()
    leads = Lead.objects.all()
    if days:
        leads = leads.filter(created_at__gte=now - dt.timedelta(days=days))
    rows = list(leads.values('id', 'source', 'status'))
    ids = [r['id'] for r in rows]
    spoke_outcomes = [o for o, _ in CallLog.OUTCOMES if o not in CallLog.UNANSWERED and o != CallLog.WRONG_NUMBER]
    spoke = set(CallLog.objects.filter(lead_id__in=ids, outcome__in=spoke_outcomes).values_list('lead_id', flat=True))
    quoted = set(CallLog.objects.filter(lead_id__in=ids, outcome=CallLog.PICKED_QUOTED).values_list('lead_id', flat=True))
    sales = {r['lead_id']: r for r in TagSale.objects.filter(lead_id__in=ids).values('lead_id').annotate(tags=Sum('quantity'), revenue=Sum('total'))}
    stages = ('leads', 'spoke', 'quoted', 'ordered', 'activated')
    total, by_source = dict.fromkeys(stages, 0), {}
    total.update(tags=0, revenue=0)
    for r in rows:
        ordered = r['status'] in (Lead.WON, Lead.ACTIVATED) or r['id'] in sales
        activated = r['status'] == Lead.ACTIVATED
        q = r['id'] in quoted or ordered
        sp = r['id'] in spoke or q
        sale = sales.get(r['id'], {})
        src = by_source.setdefault(r['source'] or 'Unknown', dict.fromkeys(stages, 0) | {'tags': 0, 'revenue': 0})
        for bucket in (total, src):
            bucket['leads'] += 1
            bucket['spoke'] += sp
            bucket['quoted'] += q
            bucket['ordered'] += ordered
            bucket['activated'] += activated
            bucket['tags'] += sale.get('tags') or 0
            bucket['revenue'] += sale.get('revenue') or 0
    table = []
    for name, v in by_source.items():
        table.append({'source': name, **v, 'conversion': round(100 * v['ordered'] / v['leads']) if v['leads'] else 0})
    table.sort(key=lambda x: (-x['ordered'], -x['leads']))
    total['conversion'] = round(100 * total['ordered'] / total['leads']) if total['leads'] else 0
    funnel = [{'label': l, 'count': total[k], 'pct': round(100 * total[k] / total['leads']) if total['leads'] else 0}
              for k, l in (('leads', 'Lead'), ('spoke', 'Spoke'), ('quoted', 'Price quoted'), ('ordered', 'Order'), ('activated', 'Activated'))]
    week = now - dt.timedelta(days=7)
    return {'funnel': funnel, 'total': total, 'sources': table,
            'week': {'new_leads': Lead.objects.filter(created_at__gte=week).count(),
                     'calls': CallLog.objects.filter(called_at__gte=week).count(),
                     'orders': TagSale.objects.filter(created_at__gte=week).count(),
                     'overdue': Lead.objects.filter(due_filter(now)).count()}}


def due_filter(now=None):
    """Open leads whose follow-up time has come."""
    return Q(status__in=Lead.OPEN, next_follow_up__isnull=False, next_follow_up__lte=now or timezone.now())


def due_count(assigned_to: str | None = None) -> int:
    qs = Lead.objects.filter(due_filter())
    return qs.filter(assigned_to=assigned_to).count() if assigned_to else qs.count()


def summary(now=None) -> dict:
    now = now or timezone.now()
    month_start = timezone.localdate().replace(day=1)
    sold = TagSale.objects.filter(sold_on__gte=month_start).aggregate(tags=Sum('quantity'), revenue=Sum('total'), n=Count('id'))
    by_status = dict(Lead.objects.values_list('status').annotate(n=Count('id')))
    return {
        'due': Lead.objects.filter(due_filter(now)).count(),
        'not_picked': by_status.get(Lead.NOT_REACHABLE, 0),
        'new': by_status.get(Lead.NEW, 0),
        'interested': by_status.get(Lead.INTERESTED, 0),
        'won': by_status.get(Lead.WON, 0),
        'total': sum(by_status.values()),
        'month_tags': sold['tags'] or 0, 'month_revenue': sold['revenue'] or 0, 'month_sales': sold['n'] or 0,
    }
