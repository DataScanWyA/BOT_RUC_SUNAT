# Bot de consulta RUC SUNAT en Python

Proyecto independiente del bot C#. Usa cuatro navegadores Camoufox, prioriza las filas de
PETICION_CONSULTA_RUC_SUNAT con PRIORIDAD=1, luego PRIORIDAD=2 y, cuando no hay peticiones disponibles, recorre
EMPRESA por ID en lotes de 20. Al completar la tabla espera 10 segundos y reinicia.

## Preparación

1. Instale Python 3.11+ de 64 bits y Microsoft ODBC Driver 17 o 18 for SQL Server.
2. Ejecute Preparar.cmd. Crea .venv dentro de esta carpeta e instala las dependencias.
3. Edite `.env` y reemplace los valores de ejemplo con la conexión a DATASCAN2.
   El archivo está excluido de Git. También puede definir `BOT_SQL_CONNECTION_STRING`
   en el entorno; esa variable tiene prioridad sobre `.env`.
   Formato de ejemplo:
   DRIVER={ODBC Driver 18 for SQL Server};SERVER=SERVIDOR\INSTANCIA;DATABASE=DATASCAN2;UID=USUARIO;PWD=CLAVE;TrustServerCertificate=yes
4. Compruebe que en DATASCAN2 están instalados SP_CONSULTA_SUNAT_RUC,
   SP_SIGUIENTE_EMPRESA_ACTUALIZAR, SP_SCRAPPER_ACTUALIZARRUC_V2,
   SP_REPRESENTANTE_DELETE y SP_SCRAPPER_ACTUALIZAR__PETICION_SUNAT,
   con las mismas versiones que usa el proyecto C#.
   Ejecute `agregar_error_consulta.sql` en la misma base antes de usar esta versión.
   Para el orden 1, 2 y barrido, aplique `sql/SP_CONSULTA_SUNAT_RUC_prioridades_1_2.sql`
   en la base de datos que utiliza el bot.
5. Detenga el bot C# antes de iniciar este bot, para evitar dos barridos simultáneos.
6. Ejecute Iniciar.cmd.

El progreso y los reintentos del barrido se guardan en state/; el log en bot.log.
El proyecto no contiene ni copia credenciales.
