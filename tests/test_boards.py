import unittest
from datetime import date
from unittest.mock import patch
from email.message import Message
import boards

class LliriaListing(unittest.TestCase):
 def test_reads_embedded_official_rows_and_relevant_selection(self):
  page='var dataset_TABLON = [{"dboid":"17","descriptionProc":"Convocatoria seleccion personal docente Taller de Empleo","pubDateIni":{"year":2026,"month":10,"day":2}},{"dboid":"18","descriptionProc":"Subvencion de deportes","pubDateIni":{"year":2026,"month":10,"day":2}}];'
  text,relevant,count=boards.lliria_listing(page,date(2026,10,2))
  self.assertEqual(count,2)
  self.assertIn('Subvencion de deportes',text)
  self.assertEqual([item['id'] for item in relevant],['17'])

class Response:
 def __init__(self,text):self.data=text.encode();self.headers=Message()
 def __enter__(self):return self
 def __exit__(self,*args):pass
 def read(self,n):return self.data[:n]

class Opener:
 def __init__(self,pages):self.pages=iter(pages);self.requests=[]
 def open(self,request,timeout):self.requests.append(request);return Response(next(self.pages))

class Pagination(unittest.TestCase):
 def test_alzira_two_pages(self):
  opener=Opener(['var TOTAL_LENGTH=2; var PAGINATION=1;<div id="edicto_1">Taller Publicado: hoy</div>', '<div id="edicto_2">Empleo Publicado: ayer</div>'])
  with patch.object(boards,'build_opener',return_value=opener):
   text,children,evidence=boards.collect({'entity':'Alzira','url':'https://sedeelectronica.alzira.es/PortalCiudadano/tablonEdictos.do?formAction=btTablonEdictos'})
  self.assertEqual(evidence['announcements'],2)
  self.assertEqual(len(children),2)
  self.assertIsNone(opener.requests[1].data)
  self.assertIn('st=1',opener.requests[1].full_url)
 def test_alzira_repeated_page_fails(self):
  page='var TOTAL_LENGTH=2; var PAGINATION=1;<div id="edicto_1">Taller Publicado: hoy</div>'
  with patch.object(boards,'build_opener',return_value=Opener([page,page])), self.assertRaisesRegex(ValueError,'incompleta'):
   boards.collect({'entity':'Alzira','url':'https://sedeelectronica.alzira.es/test'})
 def test_silla_two_pages(self):
  first='Página 1 de 2<select name="ctl00$ctl00$cphM$cph$ddlPaginaAnuncios"><option value="0">1</option></select><tr><a href="anuncio.aspx?id=1">Taller</a></tr>'
  second='<tr><a href="anuncio.aspx?id=2">Docente</a></tr>'
  opener=Opener([first,second])
  with patch.object(boards,'build_opener',return_value=opener):
   text,children,evidence=boards.collect({'entity':'Silla','url':'https://silla.sede.dival.es/tablondeanuncios/'})
  self.assertEqual(evidence['announcements'],2)
  self.assertEqual(len(children),2)
  self.assertIn(b'__EVENTTARGET=',opener.requests[1].data)
 def test_silla_empty_page_fails(self):
  with patch.object(boards,'build_opener',side_effect=[Opener(['Página 1 de 1']),Opener(['Página 1 de 1'])]) as build, patch.object(boards.time,'sleep'), self.assertRaisesRegex(ValueError,'vacío'):
   boards.collect({'entity':'Silla','url':'https://silla.sede.dival.es/tablondeanuncios/'})
  self.assertEqual(build.call_count,2)
 def test_almussafes_restarts_from_first_page_after_unreadable_pagination(self):
  page1='Página 1 de 2<select name="ctl00$ctl00$cphM$cph$ddlPaginaAnuncios"><option value="0">1</option></select>'
  initial=Opener([page1+'<tr><a href="anuncio.aspx?id=1">Taller</a></tr>', '<html>Temporal</html>'])
  recovered=Opener([page1+'<tr><a href="anuncio.aspx?id=7">Taller</a></tr>', '<tr><a href="anuncio.aspx?id=8">Docente</a></tr>'])
  with patch.object(boards,'build_opener',side_effect=[initial,recovered]), patch.object(boards.time,'sleep'):
   _,children,evidence=boards.collect({'entity':'Almussafes','url':'https://almussafes.sede.dival.es/tablondeanuncios/'})
  self.assertEqual(evidence['pages'],2)
  self.assertEqual(evidence['announcements'],2)
  self.assertIsNone(recovered.requests[0].data)
  self.assertEqual([x['url'].rsplit('=',1)[1] for x in children],['7','8'])
 def test_dival_board_preserves_entity(self):
  page='Página 1 de 1<tr><a href="anuncio.aspx?id=7">Selección docente Taller de Empleo</a></tr>'
  with patch.object(boards,'build_opener',return_value=Opener([page])):
   text,children,evidence=boards.collect({'entity':'Manises','url':'https://manises.sedipualba.es/tablondeanuncios/'})
  self.assertEqual(children[0]['entity'],'Manises')
 def test_modern_board_emits_stable_relevant_row(self):
  page='<div class="AdvertisementBoardListPanel"><table><tr><a href="/preview-document/abc">Convocatoria selección docente Escuela Taller FESTA</a></tr><tr><a href="/preview-document/xyz">Corte de tráfico</a></tr></table></div>'
  with patch.object(boards,'build_opener',return_value=Opener([page])):
   text,children,evidence=boards.collect({'entity':'Bétera','url':'https://betera.sedelectronica.es/board'})
  self.assertEqual(len(children),1)
  self.assertEqual(children[0]['kind'],'listing_notice')
  self.assertEqual(children[0]['entity'],'Bétera')
