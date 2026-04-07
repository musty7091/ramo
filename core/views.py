import os
import git
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.utils import timezone
from django.db.models import Sum, Q, Prefetch
from django.http import HttpResponse 
from django.views.decorators.csrf import csrf_exempt
from .models import Personel, Puantaj, FinansalHareket, TaksitliAvans, MaasBordrosu, IslemLog
from .forms import PuantajForm, FinansalIslemForm, TaksitliAvansForm
from datetime import datetime
from decimal import Decimal
import calendar
import pandas as pd
import io
from core.services.maas_engine import maas_hesapla

# --- TÜRKÇE AY İSİMLERİ ---
TURKCE_AYLAR = [
    "", "Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran",
    "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"
]

# --- YARDIMCI FONKSİYONLAR ---

@csrf_exempt
def update_server(request):
    if request.method == "POST":
        # Projenizin ana dizini
        repo = git.Repo('/home/avlumaas/avlumaas')
        origin = repo.remotes.origin
        
        # GitHub'dan en güncel hali çek
        origin.pull()
        
        # Sitenin kendisini yeniden başlatması için dokunmatik dosya
        # (PythonAnywhere bu dosya güncellenince Reload yapar)
        wsgi_file = '/var/www/avlumaas_pythonanywhere_com_wsgi.py'
        os.utime(wsgi_file, None)
        
        return HttpResponse("Güncelleme Başarılı", status=200)
    else:
        return HttpResponse("Sadece POST isteği kabul edilir", status=400)

def _log_kaydet(request, tur, konu, detay, personel=None):
    """
    Sistemdeki önemli işlemleri veritabanına log olarak kaydeder.
    """
    if request.user.is_authenticated:
        try:
            IslemLog.objects.create(
                kullanici=request.user,
                islem_turu=tur,
                konu=konu,
                detay=detay,
                ilgili_personel=personel
            )
        except Exception as e:
            print(f"Log kaydı hatası: {e}")

def _maas_verilerini_hesapla(yil, ay):
    """
    Verilen yıl ve ay için maaş verilerini getirir.
    Önce MaasBordrosu tablosuna bakar (Sabitlenmiş mi?),
    Yoksa canlı hesaplama yapar.
    """
    # 1. Önce veritabanında kesinleşmiş bordro var mı diye bak
    kayitli_bordrolar = MaasBordrosu.objects.filter(donem__year=yil, donem__month=ay).select_related('personel')
    
    if kayitli_bordrolar.exists():
        # --- KAYITLI VERİDEN OKUMA (SNAPSHOT) ---
        rapor_listesi = []
        for b in kayitli_bordrolar:
            # Geriye dönük ana hakediş tahmini (Gösterim tutarlılığı için)
            ana_hakedis_tahmini = (
                b.net_odenecek
                + b.toplam_kesinti
                - b.toplam_prim
                - b.mesai_ucreti
            )
            
            rapor_listesi.append({
                'personel': b.personel,
                'calistigi_gun': b.calistigi_gun,
                'gelmedigi_gun': b.gelmedigi_gun,
                'ana_hakedis': ana_hakedis_tahmini,
                'toplam_mesai': b.mesai_saati,
                'mesai_ucreti': b.mesai_ucreti,
                'toplam_prim': b.toplam_prim,
                'toplam_kesinti': b.toplam_kesinti,
                'net_maas': b.net_odenecek,
                'durum': 'kesinlesmis'
            })
        return True, rapor_listesi

    else:
        # --- CANLI HESAPLAMA (LIVE CALCULATION) MERKEZİ MOTOR İLE ---
        puantaj_query = Puantaj.objects.filter(tarih__year=yil, tarih__month=ay)
        hareket_query = FinansalHareket.objects.filter(tarih__year=yil, tarih__month=ay)
        taksit_query = TaksitliAvans.objects.filter(tamamlandi=False)

        personeller = Personel.objects.filter(aktif_mi=True).prefetch_related(
            Prefetch('puantajlar', queryset=puantaj_query, to_attr='aylik_puantajlar'),
            Prefetch('finansal_hareketler', queryset=hareket_query, to_attr='aylik_hareketler'),
            Prefetch('taksitli_avanslar', queryset=taksit_query, to_attr='aktif_taksitler')
        )

        rapor_listesi = []
        for p in personeller:
            # Puantaj verilerini ayrıştırıyoruz
            calistigi_gun = 0
            gelmedigi_gun = 0
            haftalik_izin_gun = 0 # Haftalık izinleri ayrı sayıyoruz
            toplam_mesai = Decimal("0")
            
            for pt in p.aylik_puantajlar:
                if pt.durum == 'geldi':
                    calistigi_gun += 1
                elif pt.durum == 'haftalik_izin':
                    haftalik_izin_gun += 1
                elif pt.durum == 'gelmedi':
                    gelmedigi_gun += 1
                toplam_mesai += pt.hesaplanan_mesai_saati or Decimal("0")

            # Finansal Hareketler
            toplam_prim = Decimal("0")
            diger_kesintiler = Decimal("0")
            for h in p.aylik_hareketler:
                if h.islem_tipi == 'prim':
                    toplam_prim += h.tutar
                else:
                    diger_kesintiler += h.tutar
            
            # Taksitler
            taksit_kesintisi = sum((t.aylik_kesinti for t in p.aktif_taksitler), Decimal("0"))

            # Merkezi Maaş Motorunu Çağırma (Haftalık İzin Parametresi Eklendi)
            maas_param = p.maas_tutari if p.calisma_tipi == 'aylik' else None
            gunluk_param = p.maas_tutari if p.calisma_tipi == 'gunluk' else None

            hesap = maas_hesapla(
                yil=yil,
                ay=ay,
                maas_tutari=maas_param,
                gunluk_ucret=gunluk_param,
                geldigi_gun=calistigi_gun,
                gelmedigi_gun=gelmedigi_gun,
                izin_gun=haftalik_izin_gun,
                mesai_saat=toplam_mesai,
                saatlik_ucret=p.ozel_mesai_ucreti,
                prim=toplam_prim
            )

            # Motorun ürettiği net maaştan, motorda olmayan avans ve taksit kesintilerini çıkarıyoruz
            toplam_kesinti = diger_kesintiler + taksit_kesintisi + hesap['kesinti']
            net_maas = hesap['net_maas'] - diger_kesintiler - taksit_kesintisi

            rapor_listesi.append({
                'personel': p,
                'calistigi_gun': calistigi_gun + haftalik_izin_gun, # Raporda toplam hakediş günü görünsün
                'gelmedigi_gun': gelmedigi_gun,
                'ana_hakedis': hesap['ana_hakedis'],
                'toplam_mesai': toplam_mesai,
                'mesai_ucreti': hesap['mesai_ucreti'],
                'toplam_prim': toplam_prim,
                'toplam_kesinti': toplam_kesinti,
                'net_maas': net_maas,
                'durum': 'taslak'
            })
        
        return False, rapor_listesi

# --- VIEW FONKSİYONLARI ---

@login_required
def ana_sayfa(request):
    bugun = timezone.now().date()
    
    toplam_personel = Personel.objects.filter(aktif_mi=True).count()
    bugun_gelen = Puantaj.objects.filter(tarih=bugun, durum__in=['geldi', 'haftalik_izin']).count()
    gelmeyen = toplam_personel - bugun_gelen
    
    bu_ay_avans = FinansalHareket.objects.filter(
        tarih__year=bugun.year,
        tarih__month=bugun.month,
        islem_tipi__in=['basit_avans', 'kasa_acigi', 'alisveris']
    ).aggregate(Sum('tutar'))['tutar__sum'] or 0

    son_hareketler = FinansalHareket.objects.select_related('personel').order_by('-id')[:5]

    return render(request, 'core/ana_sayfa.html', {
        'toplam_personel': toplam_personel,
        'bugun_gelen': bugun_gelen,
        'gelmeyen': gelmeyen,
        'bu_ay_avans': bu_ay_avans,
        'son_hareketler': son_hareketler,
        'bugun': bugun,
    })

@login_required
def personel_listesi(request):
    personeller = Personel.objects.filter(aktif_mi=True)
    return render(request, 'core/personel_listesi.html', {'personeller': personeller})

@login_required
def personel_detay(request, personel_id):
    personel = get_object_or_404(Personel, id=personel_id)
    bugun = timezone.now().date()

    try:
        yil = int(request.GET.get('yil', bugun.year))
        ay = int(request.GET.get('ay', bugun.month))
    except ValueError:
        yil = bugun.year
        ay = bugun.month

    secilen_tarih_baslangic = datetime(yil, ay, 1).date()
    mevcut_tarih_baslangic = datetime(bugun.year, bugun.month, 1).date()

    if secilen_tarih_baslangic < mevcut_tarih_baslangic:
        if not request.user.is_superuser:
            messages.warning(request, "Geçmiş dönem kayıtlarını görüntüleme yetkiniz yok. Güncel döneme yönlendirildiniz.")
            return redirect(f'/personel/{personel.id}/')

    if request.method == 'POST':
        if 'basit_islem' in request.POST:
            form = FinansalIslemForm(request.POST)
            if form.is_valid():
                islem = form.save(commit=False)
                islem.personel = personel
                islem.save()
                
                _log_kaydet(request, 'ekleme', 'Finansal Hareket', 
                           f"{islem.tutar} TL tutarında {islem.get_islem_tipi_display()} eklendi. Açıklama: {islem.aciklama}", 
                           personel)
                
                messages.success(request, 'İşlem eklendi.')
                return redirect(f'/personel/{personel.id}/?ay={ay}&yil={yil}')
    else:
        finans_form = FinansalIslemForm(initial={'personel': personel})

    hareketler = personel.finansal_hareketler.filter(
        tarih__year=yil, 
        tarih__month=ay
    ).order_by('-tarih')

    avanslar = personel.taksitli_avanslar.all()

    return render(request, 'core/personel_detay.html', {
        'personel': personel,
        'hareketler': hareketler,
        'avanslar': avanslar,
        'finans_form': finans_form,
        'yil': yil,
        'ay': ay,
        'ay_adi': TURKCE_AYLAR[ay]
    })

@login_required
def finansal_hareket_sil(request, islem_id):
    islem = get_object_or_404(FinansalHareket, id=islem_id)
    personel = islem.personel
    
    if MaasBordrosu.objects.filter(
        personel=personel, 
        donem__year=islem.tarih.year, 
        donem__month=islem.tarih.month
    ).exists():
        messages.error(request, f"⛔ HATA: {TURKCE_AYLAR[islem.tarih.month]} {islem.tarih.year} dönemi kapatıldığı için bu işlem silinemez!")
        return redirect('personel_detay', personel_id=personel.id)
    
    _log_kaydet(request, 'silme', 'Finansal Hareket', 
               f"{islem.tutar} TL tutarında {islem.get_islem_tipi_display()} silindi. Tarih: {islem.tarih}", 
               personel)
    
    islem.delete()
    messages.success(request, 'İşlem başarıyla silindi.')
    return redirect('personel_detay', personel_id=personel.id)

@login_required
def finansal_hareket_duzenle(request, islem_id):
    """
    Girilen bir finansal hareketi (avans, prim vb.) günceller.
    """
    islem = get_object_or_404(FinansalHareket, id=islem_id)
    personel = islem.personel
    
    # Güvenlik: Eğer o aya ait bordro kesinleşmişse düzenlemeye izin verme
    if MaasBordrosu.objects.filter(
        personel=personel, 
        donem__year=islem.tarih.year, 
        donem__month=islem.tarih.month
    ).exists():
        messages.error(request, "⛔ Bu dönemin bordrosu kesildiği için işlem üzerinde değişiklik yapılamaz!")
        return redirect('personel_detay', personel_id=personel.id)

    if request.method == 'POST':
        eski_tutar = islem.tutar
        eski_tip = islem.get_islem_tipi_display()
        
        form = FinansalIslemForm(request.POST, instance=islem)
        if form.is_valid():
            islem = form.save()
            
            # Log kaydı oluştur
            _log_kaydet(request, 'guncelleme', 'Finansal Hareket', 
                       f"{eski_tip} ({eski_tutar} TL) -> {islem.get_islem_tipi_display()} ({islem.tutar} TL) olarak güncellendi.", 
                       personel)
            
            messages.success(request, 'İşlem başarıyla güncellendi.')
            return redirect('personel_detay', personel_id=personel.id)
    else:
        form = FinansalIslemForm(instance=islem)
    
    return render(request, 'core/finansal_hareket_form.html', {
        'form': form,
        'islem': islem,
        'personel': personel
    })

@login_required
def yoklama_al(request):
    secilen_tarih_str = request.GET.get('tarih')
    if secilen_tarih_str:
        secilen_tarih = datetime.strptime(secilen_tarih_str, '%Y-%m-%d').date()
    else:
        secilen_tarih = timezone.now().date()
    
    personeller = Personel.objects.filter(aktif_mi=True)
    
    if request.method == 'POST':
        personel_id = request.POST.get('personel_id')
        durum = request.POST.get('durum')
        giris = request.POST.get('giris_saati')
        cikis = request.POST.get('cikis_saati')
        
        kayit_tarihi_str = request.POST.get('kayit_tarihi')
        kayit_tarihi = datetime.strptime(kayit_tarihi_str, '%Y-%m-%d').date()
        
        personel = get_object_or_404(Personel, id=personel_id)
        
        puantaj, created = Puantaj.objects.get_or_create(
            personel=personel, 
            tarih=kayit_tarihi
        )
        puantaj.durum = durum
        puantaj.giris_saati = giris if giris else None
        puantaj.cikis_saati = cikis if cikis else None
        puantaj.save()
        
        messages.success(request, f'{personel.ad} güncellendi.')
        return redirect(f'/yoklama/?tarih={kayit_tarihi}')

    gunun_kayitlari = {p.personel_id: p for p in Puantaj.objects.filter(tarih=secilen_tarih)}
    
    list_data = []
    for p in personeller:
        kayit = gunun_kayitlari.get(p.id)
        list_data.append({
            'personel': p,
            'kayit': kayit
        })

    return render(request, 'core/yoklama.html', {
        'list_data': list_data, 
        'secilen_tarih': secilen_tarih
    })

@login_required
def toplu_puantaj(request, personel_id):
    personel = get_object_or_404(Personel, id=personel_id)
    
    bugun = timezone.now().date()
    try:
        yil = int(request.GET.get('yil', bugun.year))
        ay = int(request.GET.get('ay', bugun.month))
    except ValueError:
        yil = bugun.year
        ay = bugun.month
    
    _, son_gun = calendar.monthrange(yil, ay)
    
    if request.method == 'POST':
        for day in range(1, son_gun + 1):
            tarih_str = f"{yil}-{ay:02d}-{day:02d}"
            tarih_obj = datetime.strptime(tarih_str, '%Y-%m-%d').date()
            
            durum = request.POST.get(f'durum_{tarih_str}')
            giris = request.POST.get(f'giris_{tarih_str}')
            cikis = request.POST.get(f'cikis_{tarih_str}')
            
            if not durum: continue

            puantaj, created = Puantaj.objects.get_or_create(
                personel=personel,
                tarih=tarih_obj
            )
            puantaj.durum = durum
            puantaj.giris_saati = giris if giris else None
            puantaj.cikis_saati = cikis if cikis else None
            puantaj.save()
            
        messages.success(request, f'{personel.ad} için {TURKCE_AYLAR[ay]}/{yil} kayıtları güncellendi.')
        return redirect(f'/personel/{personel.id}/toplu-puantaj/?ay={ay}&yil={yil}')

    mevcut_kayitlar = {
        p.tarih.day: p 
        for p in Puantaj.objects.filter(personel=personel, tarih__year=yil, tarih__month=ay)
    }
    
    gunler_listesi = []
    for day in range(1, son_gun + 1):
        tarih_obj = datetime(yil, ay, day).date()
        kayit = mevcut_kayitlar.get(day)
        
        gunler_listesi.append({
            'tarih': tarih_obj,
            'tarih_str': f"{yil}-{ay:02d}-{day:02d}",
            'gun_adi': tarih_obj.strftime('%A'),
            'kayit': kayit
        })

    return render(request, 'core/toplu_puantaj.html', {
        'personel': personel,
        'gunler_listesi': gunler_listesi,
        'yil': yil,
        'ay': ay,
        'ay_adi': TURKCE_AYLAR[ay]
    })

@login_required
def maas_raporu(request):
    bugun = timezone.now().date()
    try:
        yil = int(request.GET.get('yil', bugun.year))
        ay = int(request.GET.get('ay', bugun.month))
    except ValueError:
        yil = bugun.year
        ay = bugun.month

    bordro_var_mi, rapor_listesi = _maas_verilerini_hesapla(yil, ay)
    genel_toplam_odenecek = sum(item['net_maas'] for item in rapor_listesi)

    return render(request, 'core/maas_raporu.html', {
        'rapor_listesi': rapor_listesi,
        'genel_toplam': genel_toplam_odenecek,
        'yil': yil,
        'ay': ay,
        'ay_adi': TURKCE_AYLAR[ay],
        'bordro_var_mi': bordro_var_mi
    })

@login_required
def maas_bordrosu_olustur(request):
    if not request.user.is_superuser:
        messages.error(request, "Bu işlemi yapmak için 'Süper Yönetici' yetkisine sahip olmalısınız!")
        return redirect('maas_raporu')
    
    if request.method != 'POST':
        return redirect('maas_raporu')
        
    bugun = timezone.now().date()
    try:
        yil = int(request.POST.get('yil', bugun.year))
        ay = int(request.POST.get('ay', bugun.month))
    except ValueError:
        return redirect('maas_raporu')
    
    puantaj_query = Puantaj.objects.filter(tarih__year=yil, tarih__month=ay)
    hareket_query = FinansalHareket.objects.filter(tarih__year=yil, tarih__month=ay)
    taksit_query = TaksitliAvans.objects.filter(tamamlandi=False)

    personeller = Personel.objects.filter(aktif_mi=True).prefetch_related(
        Prefetch('puantajlar', queryset=puantaj_query, to_attr='aylik_puantajlar'),
        Prefetch('finansal_hareketler', queryset=hareket_query, to_attr='aylik_hareketler'),
        Prefetch('taksitli_avanslar', queryset=taksit_query, to_attr='aktif_taksitler')
    )
    
    donem_tarihi = datetime(yil, ay, 1).date()
    created_count = 0
    updated_count = 0
    
    for p in personeller:
        calistigi_gun = 0
        gelmedigi_gun = 0
        haftalik_izin_gun = 0
        toplam_mesai = Decimal("0")
        
        for pt in p.aylik_puantajlar:
            if pt.durum == 'geldi':
                calistigi_gun += 1
            elif pt.durum == 'haftalik_izin':
                haftalik_izin_gun += 1
            elif pt.durum == 'gelmedi':
                gelmedigi_gun += 1
            toplam_mesai += pt.hesaplanan_mesai_saati or Decimal("0")

        toplam_prim = Decimal("0")
        diger_kesintiler = Decimal("0")
        for h in p.aylik_hareketler:
            if h.islem_tipi == 'prim':
                toplam_prim += h.tutar
            else:
                diger_kesintiler += h.tutar
        
        taksit_kesintisi = sum((t.aylik_kesinti for t in p.aktif_taksitler), Decimal("0"))
        
        maas_param = p.maas_tutari if p.calisma_tipi == 'aylik' else None
        gunluk_param = p.maas_tutari if p.calisma_tipi == 'gunluk' else None

        hesap = maas_hesapla(
            yil=yil,
            ay=ay,
            maas_tutari=maas_param,
            gunluk_ucret=gunluk_param,
            geldigi_gun=calistigi_gun,
            gelmedigi_gun=gelmedigi_gun,
            izin_gun=haftalik_izin_gun,
            mesai_saat=toplam_mesai,
            saatlik_ucret=p.ozel_mesai_ucreti,
            prim=toplam_prim
        )

        toplam_kesinti = diger_kesintiler + taksit_kesintisi + hesap['kesinti']
        net_maas = hesap['net_maas'] - diger_kesintiler - taksit_kesintisi
        
        obj, created = MaasBordrosu.objects.update_or_create(
            personel=p,
            donem=donem_tarihi,
            defaults={
                'brut_maas': p.maas_tutari,
                'calistigi_gun': calistigi_gun + haftalik_izin_gun,
                'gelmedigi_gun': gelmedigi_gun,
                'mesai_saati': toplam_mesai,
                'mesai_ucreti': hesap['mesai_ucreti'],
                'toplam_prim': toplam_prim,
                'toplam_kesinti': toplam_kesinti,
                'net_odenecek': net_maas
            }
        )
        if created:
            created_count += 1
        else:
            updated_count += 1

    _log_kaydet(request, 'kritik', 'Bordro Kesinleştirme', 
               f"{TURKCE_AYLAR[ay]} {yil} dönemi kapatıldı. ({created_count} yeni, {updated_count} güncellendi)")

    messages.success(request, f"{TURKCE_AYLAR[ay]} {yil} dönemi için Bordro oluşturuldu. ({created_count} yeni, {updated_count} güncellendi)")
    return redirect(f'/maas-raporu/?ay={ay}&yil={yil}')

@login_required
def maas_raporu_indir(request):
    bugun = timezone.now().date()
    try:
        yil = int(request.GET.get('yil', bugun.year))
        ay = int(request.GET.get('ay', bugun.month))
    except ValueError:
        yil = bugun.year
        ay = bugun.month

    _, rapor_listesi = _maas_verilerini_hesapla(yil, ay)

    data = []
    for item in rapor_listesi:
        p = item['personel']
        data.append({
            'Ad Soyad': f"{p.ad} {p.soyad}",
            'Çalışma Tipi': p.get_calisma_tipi_display(),
            'Çalıştığı Gün': item['calistigi_gun'],
            'Gelmediği Gün': item['gelmedigi_gun'],
            'Ana Hakediş': item['ana_hakedis'],
            'Mesai Saati': item['toplam_mesai'],
            'Mesai Ücreti': item['mesai_ucreti'],
            'Primler': item['toplam_prim'],
            'Kesintiler': item['toplam_kesinti'],
            'NET ÖDENECEK': item['net_maas']
        })

    df = pd.DataFrame(data)
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name=f'{ay}-{yil} Maas Raporu')
    
    buffer.seek(0)
    response = HttpResponse(buffer, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="Maas_Raporu_{ay}_{yil}.xlsx"'
    return response

@login_required
def personel_import(request):
    if request.method == 'POST' and request.FILES.get('excel_file'):
        excel_file = request.FILES['excel_file']
        
        try:
            df = pd.read_excel(excel_file)
            basarili = 0
            atlanan = 0
            
            for index, row in df.iterrows():
                try:
                    tc = str(row['TC No']).strip()
                    if Personel.objects.filter(tc_no=tc).exists():
                        atlanan += 1
                        continue

                    c_tipi_raw = str(row['Çalışma Tipi']).lower()
                    c_tipi = 'gunluk' if 'gün' in c_tipi_raw else 'aylik'
                    
                    tarih_val = row['Giriş Tarihi']
                    if pd.isna(tarih_val):
                        tarih_obj = timezone.now().date()
                    else:
                        tarih_obj = pd.to_datetime(tarih_val).date()

                    Personel.objects.create(
                        ad=row['Ad'],
                        soyad=row['Soyad'],
                        tc_no=tc,
                        telefon=row['Telefon'],
                        calisma_tipi=c_tipi,
                        maas_tutari=row['Maaş'],
                        ozel_mesai_ucreti=row.get('Mesai Ücreti', 250),
                        iban=row.get('IBAN', ''),
                        banka_adi=row.get('Banka', ''),
                        ise_giris_tarihi=tarih_obj
                    )
                    basarili += 1
                except Exception as e:
                    print(f"Satır hatası: {e}")
                    atlanan += 1
            
            messages.success(request, f"{basarili} personel başarıyla eklendi. {atlanan} kayıt atlandı.")
            return redirect('personel_listesi')

        except Exception as e:
            messages.error(request, f"Dosya okuma hatası: {e}")

    return render(request, 'core/personel_import.html')

@login_required
def download_excel_template(request):
    columns = ['Ad', 'Soyad', 'TC No', 'Telefon', 'Çalışma Tipi', 'Maaş', 'Mesai Ücreti', 'Giriş Tarihi', 'IBAN', 'Banka']
    df = pd.DataFrame(columns=columns)
    
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Personel Listesi')
    
    buffer.seek(0)
    response = HttpResponse(buffer, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="personel_sablon.xlsx"'
    return response

@login_required
def personel_pusula(request, personel_id):
    personel = get_object_or_404(Personel, id=personel_id)
    bugun = timezone.now().date()
    try:
        yil = int(request.GET.get('yil', bugun.year))
        ay = int(request.GET.get('ay', bugun.month))
    except ValueError:
        yil = bugun.year
        ay = bugun.month

    bordro = MaasBordrosu.objects.filter(personel=personel, donem__year=yil, donem__month=ay).first()
    
    if bordro:
        # Bordrodan okuma (Burada snapshot verileri kullanılır)
        calistigi_gun = bordro.calistigi_gun
        gelmedigi_gun = bordro.gelmedigi_gun
        toplam_mesai = bordro.mesai_saati
        mesai_ucreti = bordro.mesai_ucreti
        
        ana_hakedis = (
            bordro.net_odenecek
            + bordro.toplam_kesinti
            - bordro.toplam_prim
            - bordro.mesai_ucreti
        )
        toplam_prim = bordro.toplam_prim
        toplam_kesinti = bordro.toplam_kesinti
        net_maas = bordro.net_odenecek
        
        tum_hareketler = FinansalHareket.objects.filter(personel=personel, tarih__year=yil, tarih__month=ay).order_by('tarih')
        primler_listesi = tum_hareketler.filter(islem_tipi='prim')
        kesintiler_listesi = tum_hareketler.exclude(islem_tipi='prim')
        taksitler = TaksitliAvans.objects.filter(personel=personel, tamamlandi=False)
        taksit_kesintisi = 0
        fiili_gun = calistigi_gun # Bordro snapshot olduğu için detay ayrımı saklanmaz

    else:
        # --- CANLI HESAPLAMA (Sektörel İzin Sistemi Uyumu) ---
        fiili_gun = Puantaj.objects.filter(
            personel=personel,
            tarih__year=yil,
            tarih__month=ay,
            durum='geldi'
        ).count()

        haftalik_izin_gun = Puantaj.objects.filter(
            personel=personel,
            tarih__year=yil,
            tarih__month=ay,
            durum='haftalik_izin'
        ).count()

        # Toplam hakediş gün sayısı
        calistigi_gun = fiili_gun + haftalik_izin_gun

        gelmedigi_gun = Puantaj.objects.filter(
            personel=personel,
            tarih__year=yil,
            tarih__month=ay,
            durum='gelmedi'
        ).count()
        
        # Mesai (Models.py içindeki yeni mantıkla hafta tatili çalışmaları direkt artı mesai yansır)
        toplam_mesai = Puantaj.objects.filter(personel=personel, tarih__year=yil, tarih__month=ay).aggregate(Sum('hesaplanan_mesai_saati'))['hesaplanan_mesai_saati__sum'] or 0

        tum_hareketler = FinansalHareket.objects.filter(personel=personel, tarih__year=yil, tarih__month=ay).order_by('tarih')
        primler_listesi = tum_hareketler.filter(islem_tipi='prim')
        toplam_prim = primler_listesi.aggregate(Sum('tutar'))['tutar__sum'] or Decimal("0")
        
        kesintiler_listesi = tum_hareketler.exclude(islem_tipi='prim')
        diger_kesintiler = kesintiler_listesi.aggregate(Sum('tutar'))['tutar__sum'] or Decimal("0")
        
        taksitler = TaksitliAvans.objects.filter(personel=personel, tamamlandi=False)
        taksit_kesintisi = taksitler.aggregate(Sum('aylik_kesinti'))['aylik_kesinti__sum'] or Decimal("0")

        maas_param = personel.maas_tutari if personel.calisma_tipi == 'aylik' else None
        gunluk_param = personel.maas_tutari if personel.calisma_tipi == 'gunluk' else None

        hesap = maas_hesapla(
            yil=yil,
            ay=ay,
            maas_tutari=maas_param,
            gunluk_ucret=gunluk_param,
            geldigi_gun=fiili_gun,
            gelmedigi_gun=gelmedigi_gun,
            izin_gun=haftalik_izin_gun,
            mesai_saat=toplam_mesai,
            saatlik_ucret=personel.ozel_mesai_ucreti,
            prim=toplam_prim
        )

        ana_hakedis = hesap['ana_hakedis']
        mesai_ucreti = hesap['mesai_ucreti']
        toplam_kesinti = diger_kesintiler + taksit_kesintisi + hesap['kesinti']
        net_maas = hesap['net_maas'] - diger_kesintiler - taksit_kesintisi

    return render(request, 'core/personel_pusula.html', {
        'personel': personel,
        'ay': ay,
        'yil': yil,
        'ay_adi': TURKCE_AYLAR[ay],
        'calistigi_gun': calistigi_gun,
        'fiili_gun': fiili_gun,
        'haftalik_izin_gun': haftalik_izin_gun if 'haftalik_izin_gun' in locals() else 0,
        'gelmedigi_gun': gelmedigi_gun,
        'ana_hakedis': ana_hakedis,
        'toplam_mesai': toplam_mesai,
        'mesai_ucreti': mesai_ucreti,
        'primler_listesi': primler_listesi,
        'toplam_prim': toplam_prim,
        'kesintiler_listesi': kesintiler_listesi,
        'taksitler': taksitler,
        'taksit_kesintisi': taksit_kesintisi,
        'toplam_kesinti': toplam_kesinti,
        'net_maas': net_maas
    })

@login_required
def giris_cikis_raporu(request):
    bugun = timezone.now().date()
    try:
        yil = int(request.GET.get('yil', bugun.year))
        ay = int(request.GET.get('ay', bugun.month))
    except ValueError:
        yil = bugun.year
        ay = bugun.month

    personeller = Personel.objects.filter(aktif_mi=True)
    secilen_personel_id = request.GET.get('personel_id')

    kayitlar = Puantaj.objects.none()

    if secilen_personel_id:
        kayitlar = Puantaj.objects.filter(
            tarih__year=yil,
            tarih__month=ay,
            personel_id=secilen_personel_id
        ).select_related('personel').order_by('tarih')
        
        try:
            secilen_personel_id = int(secilen_personel_id)
        except ValueError:
            secilen_personel_id = None

    return render(request, 'core/giris_cikis_raporu.html', {
        'kayitlar': kayitlar,
        'yil': yil,
        'ay': ay,
        'ay_adi': TURKCE_AYLAR[ay],
        'personeller': personeller,
        'secilen_personel_id': secilen_personel_id
    })

@login_required
def giris_cikis_raporu_indir(request):
    bugun = timezone.now().date()
    try:
        yil = int(request.GET.get('yil', bugun.year))
        ay = int(request.GET.get('ay', bugun.month))
    except ValueError:
        yil = bugun.year
        ay = bugun.month

    secilen_personel_id = request.GET.get('personel_id')
    kayitlar = Puantaj.objects.none()

    if secilen_personel_id:
        kayitlar = Puantaj.objects.filter(
            tarih__year=yil,
            tarih__month=ay,
            personel_id=secilen_personel_id
        ).select_related('personel').order_by('tarih')
    
    data = []
    for k in kayitlar:
        giris = k.giris_saati.strftime('%H:%M') if k.giris_saati else '-'
        cikis = k.cikis_saati.strftime('%H:%M') if k.cikis_saati else '-'
        data.append({
            'Tarih': k.tarih.strftime('%d.%m.%Y'),
            'Gün': k.tarih.strftime('%A'),
            'Personel': f"{k.personel.ad} {k.personel.soyad}",
            'Durum': k.get_durum_display(),
            'Giriş Saati': giris,
            'Çıkış Saati': cikis,
            'Mesai (Saat)': k.hesaplanan_mesai_saati
        })

    df = pd.DataFrame(data)
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine='openpyxl') as writer:
        sheet_name = f'Giris_Cikis_{ay}_{yil}'
        df.to_excel(writer, index=False, sheet_name=sheet_name)
    
    buffer.seek(0)
    response = HttpResponse(buffer, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="Giris_Cikis_Raporu_{ay}_{yil}.xlsx"'
    return response