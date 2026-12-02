-- ============================================================================
-- PORTAL NC - ACTUALIZACION DE ESQUEMA EXISTENTE
-- Agrega el codigo C corporativo a tbl_usuario_nc.
-- Ejecutar conectado como USRFACT antes de publicar esta version del portal.
-- ============================================================================

SET DEFINE OFF
SET SERVEROUTPUT ON SIZE UNLIMITED
WHENEVER SQLERROR EXIT SQL.SQLCODE ROLLBACK

DECLARE
    v_total NUMBER;
BEGIN
    SELECT COUNT(*) INTO v_total
      FROM USER_TAB_COLUMNS
     WHERE TABLE_NAME = 'TBL_USUARIO_NC'
       AND COLUMN_NAME = 'CODIGO_COMUNICACION';

    IF v_total = 0 THEN
        EXECUTE IMMEDIATE
            'ALTER TABLE tbl_usuario_nc ADD codigo_comunicacion NVARCHAR2(20)';
        DBMS_OUTPUT.PUT_LINE('OK: columna CODIGO_COMUNICACION creada.');
    ELSE
        DBMS_OUTPUT.PUT_LINE('OK: la columna CODIGO_COMUNICACION ya existe.');
    END IF;

    -- Recupera solamente los codigos que antes se usaron como username.
    UPDATE tbl_usuario_nc
       SET codigo_comunicacion = UPPER(username)
     WHERE codigo_comunicacion IS NULL
       AND REGEXP_LIKE(username, '^[Cc][0-9]+$');

    SELECT COUNT(*) INTO v_total
      FROM USER_CONSTRAINTS
     WHERE TABLE_NAME = 'TBL_USUARIO_NC'
       AND CONSTRAINT_NAME = 'UK_USUARIO_CODIGO_COM_NC';

    IF v_total = 0 THEN
        EXECUTE IMMEDIATE
            'ALTER TABLE tbl_usuario_nc ADD CONSTRAINT uk_usuario_codigo_com_nc UNIQUE (codigo_comunicacion)';
        DBMS_OUTPUT.PUT_LINE('OK: unicidad del codigo C creada.');
    ELSE
        DBMS_OUTPUT.PUT_LINE('OK: la unicidad del codigo C ya existe.');
    END IF;

    MERGE INTO tbl_django_migrations_nc destino
    USING (
        SELECT 'accounts' app,
               '0007_usuario_codigo_comunicacion' name
          FROM dual
    ) origen
       ON (destino.app = origen.app AND destino.name = origen.name)
    WHEN NOT MATCHED THEN
        INSERT (app, name, applied)
        VALUES (origen.app, origen.name, LOCALTIMESTAMP);

    COMMIT;
END;
/

DECLARE
    v_columna NUMBER;
    v_migracion NUMBER;
BEGIN
    SELECT COUNT(*) INTO v_columna
      FROM USER_TAB_COLUMNS
     WHERE TABLE_NAME = 'TBL_USUARIO_NC'
       AND COLUMN_NAME = 'CODIGO_COMUNICACION'
       AND DATA_TYPE = 'NVARCHAR2'
       AND CHAR_LENGTH = 20;

    SELECT COUNT(*) INTO v_migracion
      FROM tbl_django_migrations_nc
     WHERE app = 'accounts'
       AND name = '0007_usuario_codigo_comunicacion';

    IF v_columna <> 1 OR v_migracion <> 1 THEN
        RAISE_APPLICATION_ERROR(
            -20501,
            'No se completo la actualizacion del codigo C de usuarios.'
        );
    END IF;

    DBMS_OUTPUT.PUT_LINE(
        'OK: CODIGO_COMUNICACION disponible y migracion Django registrada.'
    );
END;
/

SELECT id, username, codigo_comunicacion, email
  FROM tbl_usuario_nc
 ORDER BY username;

EXIT SUCCESS
