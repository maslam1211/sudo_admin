"""Admin pages for sales and lead management."""
from __future__ import annotations

import csv
import logging
import sys
import traceback

import django

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from . import lookups, service
from .models import CallLog, Lead, TagSale

logger = logging.getLogger(__name__)
TABS = ('queue', 'leads', 'sales', 'pipeline')


def _guard(request):
    if not request.session.get('admin'):
        messages.error(request, 'Admin access required')
        return redirect('admin_login')
    return None


def _render_page(request, template, ctx):
    """Render the page; if the layout fails, log why and show the classic layout instead.

    The error text is shown (collapsed) to the signed-in admin so a failure that only
    happens on the server can be reported without reading server logs.
    """
    try:
        return render(request, template, ctx)
    except Exception:
        logger.exception('sales layout failed for %s; falling back to the classic layout', request.path)
        exc = sys.exc_info()[1]
        frames = traceback.extract_tb(exc.__traceback__)
        last = frames[-1] if frames else None
        summary = f'{type(exc).__name__}: {str(exc)[:300]}'
        if last:
            summary += f'  [{last.filename.rsplit("/", 2)[-2]}/{last.filename.rsplit("/", 1)[-1]}, line {last.lineno}]'
        detail = (f'path: {request.get_full_path()}\npython {sys.version.split()[0]}, django {django.get_version()}\n\n'
                  + traceback.format_exc())
        return render(request, f'sales_legacy/{template}', {**ctx, 'layout_error': detail, 'layout_error_summary': summary})


def _actor(request):
    return request.session.get('email') or request.session.get('user_id') or 'admin'


def _safe_cell(v):
    s = '' if v is None else str(v)
    return "'" + s if s[:1] in ('=', '+', '-', '@') else s


def sales_home(request):
    deny = _guard(request)
    if deny:
        return deny
    tab = request.GET.get('tab') if request.GET.get('tab') in TABS else 'queue'
    now = timezone.now()
    ctx = {'tab': tab, 'stats': service.summary(now), 'statuses': Lead.STATUSES,
           'payments': TagSale.PAYMENTS, 'default_price': TagSale.DEFAULT_PRICE, 'today': timezone.localdate().isoformat(),
           'q': (request.GET.get('q') or '').strip(), 'status': request.GET.get('status') or ''}
    if tab == 'queue':
        ctx['due'] = Lead.objects.filter(service.due_filter(now)).order_by('next_follow_up')
        ctx['upcoming'] = (Lead.objects.filter(status__in=Lead.OPEN, next_follow_up__gt=now)
                           .order_by('next_follow_up')[:30])
        ctx['fresh'] = Lead.objects.filter(status=Lead.NEW, next_follow_up__isnull=True).order_by('created_at')[:50]
    elif tab == 'pipeline':
        days = {'7': 7, '30': 30}.get(request.GET.get('range'))
        ctx['range'] = str(days) if days else 'all'
        ctx['report'] = service.pipeline_report(days)
    elif tab == 'leads':
        qs = Lead.objects.all()
        if ctx['q']:
            qs = qs.filter(Q(name__icontains=ctx['q']) | Q(phone__icontains=ctx['q']) | Q(city__icontains=ctx['q']))
        if ctx['status'] in dict(Lead.STATUSES):
            qs = qs.filter(status=ctx['status'])
        ctx['page'] = Paginator(qs, 50).get_page(request.GET.get('page'))
    else:
        qs = TagSale.objects.select_related('lead').prefetch_related('tags')
        if ctx['q']:
            qs = qs.filter(Q(buyer_name__icontains=ctx['q']) | Q(buyer_phone__icontains=ctx['q']) | Q(organisation__icontains=ctx['q']) | Q(tags__qr_id__icontains=ctx['q']))
        ctx['page'] = Paginator(qs.distinct(), 50).get_page(request.GET.get('page'))
        ctx['open_leads'] = Lead.objects.exclude(status=Lead.INVALID).order_by('name')[:500]
    ctx['now'] = now
    return _render_page(request, 'sales.html', ctx)


@require_POST
def lead_add(request):
    deny = _guard(request)
    if deny:
        return deny
    try:
        lead = service.create_lead(request.POST, _actor(request))
    except service.SalesError as e:
        messages.error(request, str(e))
        return redirect('sales_home')
    messages.success(request, f'Lead added: {lead.name}.')
    return redirect('sales_lead', lead_id=lead.pk)


def lead_detail(request, lead_id):
    deny = _guard(request)
    if deny:
        return deny
    lead = get_object_or_404(Lead, pk=lead_id)
    if request.method == 'POST':
        action = request.POST.get('action')
        try:
            if action == 'call':
                service.log_call(lead, request.POST, _actor(request))
                messages.success(request, 'Call saved.')
            elif action == 'activate':
                service.mark_activated(lead)
                messages.success(request, 'Marked as activated.')
            elif action == 'edit':
                service.update_lead(lead, request.POST)
                messages.success(request, 'Lead updated.')
            elif action == 'sale':
                sale = service.record_sale(request.POST, _actor(request), lead=lead)
                messages.success(request, f'Sale recorded: {sale.quantity} tag(s), ₹{sale.total}.')
            else:
                messages.error(request, 'Unknown action.')
        except service.SalesError as e:
            messages.error(request, str(e))
        return redirect('sales_lead', lead_id=lead.pk)
    return _render_page(request, 'sales_lead.html', {
        'lead': lead, 'calls': lead.calls.all()[:100], 'sales': lead.sales.prefetch_related('tags'),
        'outcomes': CallLog.OUTCOMES, 'payments': TagSale.PAYMENTS, 'default_price': TagSale.DEFAULT_PRICE, 'today': timezone.localdate().isoformat(),
        'now': timezone.now(),
    })


@require_POST
def sale_add(request):
    deny = _guard(request)
    if deny:
        return deny
    try:
        sale = service.record_sale(request.POST, _actor(request))
        messages.success(request, f'Sale recorded: {sale.quantity} tag(s), ₹{sale.total}.')
    except service.SalesError as e:
        messages.error(request, str(e))
    return redirect(reverse('sales_home') + '?tab=sales')


@require_POST
def sale_delete(request, sale_id):
    deny = _guard(request)
    if deny:
        return deny
    sale = get_object_or_404(TagSale, pk=sale_id)
    sale.delete()
    messages.success(request, 'Sale removed.')
    return redirect(reverse('sales_home') + '?tab=sales')


@require_GET
def lookup(request, kind):
    """Typeahead data for the tag-ID and assigned-to pickers."""
    if not request.session.get('admin'):
        return JsonResponse({'error': 'Admin sign-in required.'}, status=401)
    q = request.GET.get('q', '')
    if kind == 'qr':
        results, error = lookups.search_qrs(q, request.GET.get('style', ''))
    elif kind == 'admins':
        results, error = lookups.search_admins(q)
    else:
        return JsonResponse({'error': 'Unknown lookup.'}, status=404)
    return JsonResponse({'results': results, 'error': error})


@require_GET
def alerts(request):
    """Polled by every admin page to refresh the sidebar badge."""
    if not request.session.get('admin'):
        return JsonResponse({'error': 'Admin sign-in required.'}, status=401)
    return JsonResponse({'due': service.due_count()})


def export_csv(request, kind):
    deny = _guard(request)
    if deny:
        return deny
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="sudotag_{kind}.csv"'
    response.write('\ufeff')
    w = csv.writer(response)
    if kind == 'sales':
        w.writerow(['Date', 'Buyer', 'Organisation', 'Mobile', 'Order', 'Dark tags', 'Light tags', 'Price per tag',
                    'Shipping', 'Total', 'Payment', 'Tag IDs', 'Recorded by', 'Notes'])
        for s in TagSale.objects.prefetch_related('tags')[:20000]:
            w.writerow([_safe_cell(v) for v in (s.sold_on, s.buyer_name, s.organisation, s.buyer_phone,
                                                'Bulk' if s.is_bulk else 'Individual', s.dark_qty, s.light_qty,
                                                s.unit_price, s.shipping_charge, s.total, s.get_payment_mode_display(),
                                                ', '.join(t.qr_id for t in s.tags.all()), s.recorded_by, s.notes)])
    elif kind == 'leads':
        w.writerow(['Name', 'Mobile', 'City', 'Source', 'Status', 'Not-picked attempts', 'Next follow-up', 'Last called', 'Assigned to', 'Notes'])
        for l in Lead.objects.all()[:20000]:
            w.writerow([_safe_cell(v) for v in (l.name, l.phone, l.city, l.source, l.get_status_display(), l.attempts,
                                                timezone.localtime(l.next_follow_up).strftime('%Y-%m-%d %H:%M') if l.next_follow_up else '',
                                                timezone.localtime(l.last_called_at).strftime('%Y-%m-%d %H:%M') if l.last_called_at else '',
                                                l.assigned_to, l.notes)])
    else:
        return HttpResponse(status=404)
    return response
